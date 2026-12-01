"""Bounded game-authoritative Match Director for opted-in Conflict matches."""

import asyncio
import hashlib
import logging
import math
import os
import re
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

from director_choice import MODEL_DEADLINE_S, model_payload, parse_choice
from dynamic_world import ContentError, DynamicWorld, DynamicWorldReport, LIVE_SECONDS, MAX_REVISION, NodeFields, hold_slot_available
from terrain_maps import TERRAINS


ROLES = ("guard", "investigate", "escort", "return_to_reserve")
Role = Literal["guard", "investigate", "escort", "return_to_reserve"]
Capability = Literal["guard", "investigate", "escort", "return_to_reserve", "reserve_group", "player_guidance", "recovery"]
Mode = Literal["off", "observe", "assist", "auto"]
_Id = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
_Session = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,128}$")]
_Group = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.:-]{1,64}$")]
_Terrain = Literal["everon", "arland"]
_Revision = Annotated[int, Field(ge=0, le=MAX_REVISION)]
_Seconds = Annotated[int, Field(ge=15, le=600)]
_Count = Annotated[int, Field(ge=0, le=MAX_REVISION)]
_Reason = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_:-]{0,80}$")]
_GROUP_PATTERN = re.compile(r"[a-zA-Z0-9_.:-]{1,64}")
_MODE_WRITES = {"assist", "auto"}
_FACTIONS = {"US", "USSR"}
_MANUAL_TTL = 90
_DIRECTIVE_WINDOW = 35
_MODEL_INTERVAL = 25
_PROPOSAL_TTL = 70
_ZONE_CLEARANCE = 240
_MAX_CONTENT = 2
_MAX_TOTAL_CONTENT = 4
# Draw-aware sectors and census pads (DESIGN.md 2.7). Both are optional inputs: without them
# the Director plans with SECTORS and the reported anchors exactly as before.
DRAW_SECTORS_ENV = "GODMODE_DIRECTOR_DRAW_SECTORS"
_SECTOR_ID = re.compile(r"[a-z0-9_-]{1,24}")  # dynamic_world.DirectorNode.sector_id
_DRAW_ID = re.compile(r"[A-Za-z0-9_]{1,16}")
_SECTOR_MARGIN = 30          # sector points stay this far inside the terrain extent
_SECTOR_SPACING = 100        # the two anchors of a set are at least this far apart
_HQ_RING = 300               # census HQ ring (validator check 5)
_PAD_MARGIN = 5              # a node keeps its radius plus this margin outside every pad
_MAX_PADS = 512
_HQ_CAPABLE = 4096           # census base flag (WIRE_CONTRACT.md 5.3)
_PAD_ZONES = frozenset({"no_vehicle", "keep_clear", "minefield"})

log = logging.getLogger("gm.match_director")

Pad = tuple[float, float, float]


def draw_sectors_setting(value: str | None) -> bool:
    """Parse ``GODMODE_DIRECTOR_DRAW_SECTORS``: ``off`` (the default) or ``on``."""
    text = (value or "off").strip().lower()
    if text not in ("off", "on"):
        raise ValueError(f"{DRAW_SECTORS_ENV} must be off or on")
    return text == "on"


def _pad(x, z, r) -> Pad | None:
    values = (x, z, r)
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
        return None
    if abs(x) > 100_000 or abs(z) > 100_000 or not 0 <= r <= 5000:
        return None
    return float(x), float(z), float(r)


def _clean_pads(pads: Iterable | None) -> tuple[Pad, ...]:
    """Keep-out circles as (x, z, r): tuples or objects with x, z and r. Malformed entries are skipped."""
    out = []
    for entry in pads or ():
        if len(out) >= _MAX_PADS:
            break
        if isinstance(entry, (tuple, list)):
            pad = _pad(*entry) if len(entry) == 3 else None
        else:
            pad = _pad(getattr(entry, "x", None), getattr(entry, "z", None), getattr(entry, "r", None))
        if pad:
            out.append(pad)
    return tuple(out)


def census_pads(bases: Iterable = (), zones: Iterable = ()) -> tuple[Pad, ...]:
    """Keep-out circles for Director node positions from the census and the policy zones.

    ``bases`` are census base rows (objects with x, z, r and flags, such as
    ``opening_census.Verdict``): each gives its base radius, and an HQ-capable base (flag 4096)
    also gives a 300 m HQ ring. ``zones`` are policy circles (objects with kind, x, z and r, such
    as ``opening_wire.Zone``); minefields (``no_vehicle``) and ``keep_clear`` circles are kept.
    Pass the result to ``MatchDirector.plan(pads=...)``.
    """
    rows = []
    for base in bases or ():
        x, z, r = getattr(base, "x", None), getattr(base, "z", None), getattr(base, "r", None)
        rows.append((x, z, r))
        flags = getattr(base, "flags", 0)
        if isinstance(flags, int) and not isinstance(flags, bool) and flags & _HQ_CAPABLE:
            rows.append((x, z, _HQ_RING))
    for zone in zones or ():
        if getattr(zone, "kind", None) in _PAD_ZONES:
            rows.append((getattr(zone, "x", None), getattr(zone, "z", None), getattr(zone, "r", None)))
    return _clean_pads(rows)


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)


class Budget(_Wire):
    group_limit: _Count
    groups_in_use: _Count
    assignment_limit: _Count
    assignments_in_use: _Count
    server_fps: float | None = Field(default=None, ge=0)


class _Ack(_Wire):
    operation_id: _Id
    revision: _Revision
    status: Literal["applied", "rejected"]
    reason: _Reason = ""


class Assignment(_Wire):
    operation_id: _Id
    group_id: _Group
    role: Role | Literal["manual"]
    state: Literal["started", "completed", "failed", "expired", "released"]
    seconds_remaining: int | float = Field(ge=0, le=600)
    reason: _Reason = ""


class DirectorRuntime(_Wire):
    version: int = Field(ge=1, le=1)
    session_id: _Session
    terrain_id: _Terrain
    scenario_id: Literal["conflict"]
    revision: _Revision
    capabilities: list[Capability] = Field(max_length=7)
    budget: Budget
    ack: _Ack | None = None
    assignments: list[Assignment] = Field(max_length=64)

    @model_validator(mode="after")
    def valid_snapshot(self):
        if self.ack and (not self.revision or self.ack.revision != self.revision):
            raise ValueError("Receipt must match runtime revision")
        if len(set(self.capabilities)) != len(self.capabilities):
            raise ValueError("Duplicate capabilities")
        started = [a.group_id for a in self.assignments if a.state == "started"]
        if len(set(started)) != len(started) or len({a.operation_id for a in self.assignments}) != len(self.assignments):
            raise ValueError("Conflicting squad assignments")
        return self


class _SetMode(_Wire):
    action: Literal["set_mode"]
    mode: Mode


class _Approve(_Wire):
    action: Literal["approve"]
    session_id: _Session
    proposal_id: _Id


class _Reserve(_Wire):
    action: Literal["reserve"]
    session_id: _Session
    group_id: _Group
    ttl_s: _Seconds


class _Release(_Wire):
    action: Literal["release"]
    session_id: _Session
    group_id: _Group


class DirectorAction(RootModel):
    root: Annotated[_SetMode | _Approve | _Reserve | _Release, Field(discriminator="action")]


Point = tuple[float, float]


@dataclass(frozen=True, slots=True)
class Sector:
    id: str
    label: str
    center: Point  # Public dashboard center, not a placement coordinate.
    anchor: Point  # Curated dry objective placement.
    landmark: Point  # Independently allowlisted by the game's guidance handler.


def _landmark(terrain: str, label: str) -> Point:
    return next((x, z) for name, x, z in TERRAINS[terrain].places if name == label)


SECTORS: dict[str, tuple[Sector, Sector]] = {
    "everon": (
        Sector("east", "East approaches", (4800.0, 4780.0), (4505.33, 4658.63), _landmark("everon", "Figari")),
        Sector("west", "West approaches", (3550.0, 4210.0), (3852.58, 4447.33), _landmark("everon", "Morton")),
    ),
    "arland": (
        Sector("south", "Arleville approaches", (2776.831, 1623.51), (2861.96, 1699.02), _landmark("arland", "Arleville")),
        Sector("north", "Signal Hill approaches", (2506.83, 2267.231), (2489.31, 2527.37), _landmark("arland", "Signal Hill")),
    ),
}


SectorProvider = Callable[[str, str], "list[Sector] | None"]


def _xz(value) -> Point | None:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        return None
    x, z = value
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in (x, z)):
        return None
    return float(x), float(z)


def _checked_sectors(terrain: str, offered) -> tuple[Sector, ...] | None:
    """A provider's sectors as Director sectors, or None when any rule fails.

    Exactly two sectors with distinct lower-case ids that fit ``DirectorNode.sector_id`` and differ
    from the default ids; centers and anchors inside the terrain extent; anchors at least 100 m
    apart; each landmark exactly one of the terrain's guidance places, which the game's guidance
    handler allowlists independently.
    """
    if not isinstance(offered, (list, tuple)) or len(offered) != 2:
        return None
    min_x, min_z, max_x, max_z = TERRAINS[terrain].extent
    landmarks = {(x, z) for _name, x, z in TERRAINS[terrain].places}
    defaults = {sector.id for sector in SECTORS[terrain]}
    out = []
    for row in offered:
        ident, label = getattr(row, "id", None), getattr(row, "label", None)
        center, anchor = _xz(getattr(row, "center", None)), _xz(getattr(row, "anchor", None))
        landmark = _xz(getattr(row, "landmark", None))
        if not isinstance(ident, str) or not isinstance(label, str) or None in (center, anchor, landmark):
            return None
        ident = ident.lower()
        label = " ".join(label.split())[:64]
        if not _SECTOR_ID.fullmatch(ident) or ident in defaults or not label or not label.isprintable():
            return None
        if not all(min_x + _SECTOR_MARGIN <= x <= max_x - _SECTOR_MARGIN
                   and min_z + _SECTOR_MARGIN <= z <= max_z - _SECTOR_MARGIN for x, z in (center, anchor)):
            return None
        if landmark not in landmarks:
            return None
        out.append(Sector(ident, label, center, anchor, landmark))
    first, second = out
    if first.id == second.id or _d2(first.anchor, second.anchor) < _SECTOR_SPACING ** 2:
        return None
    return tuple(out)


def _digest(*parts) -> str:
    return hashlib.blake2s(repr(parts).encode(), digest_size=16).hexdigest()


def _d2(left: Point, right: Point) -> float:
    return (left[0] - right[0]) ** 2 + (left[1] - right[1]) ** 2


def _point(entry: dict, world: DynamicWorldReport) -> Point | None:
    pos = entry.get("position")
    if not isinstance(pos, list) or len(pos) != 3:
        return None
    x, z = pos[0], pos[2]
    if (type(x) not in (int, float) or type(z) not in (int, float)
            or not math.isfinite(x) or not math.isfinite(z) or (abs(x) <= 1 and abs(z) <= 1)):
        return None
    b = world.bounds
    return (x, z) if b.min_x <= x <= b.max_x and b.min_z <= z <= b.max_z else None


def _positions(node: NodeFields) -> tuple[Point, ...]:
    return ((node.x, node.z), (node.delivery_x, node.delivery_z)) if node.kind == "recovery" else ((node.x, node.z),)


@dataclass(frozen=True, slots=True)
class _Offer:
    sector: Sector
    node: NodeFields
    previous: str | None

    @property
    def kind(self):
        return "follow_up" if self.node.kind == "hidden_discovery" else self.node.kind

    @property
    def label(self):
        return {"hold_zone": "Hold the sector", "follow_up": "Continue the sector route",
                "recovery": "Recover and deliver"}[self.kind]

    @property
    def reason(self):
        return "regional_spotlight" if self.kind == "hold_zone" else "previous_beat_completed"

    def public(self, ident: str) -> dict:
        return {"id": ident, "kind": self.kind, "sector_id": self.sector.id, "label": self.label}


@dataclass(slots=True)
class _Frame:
    signature: tuple
    offers: dict[str, _Offer]
    rule_choice: str
    end: float
    pick: str
    model_until: float = 0
    model_result: tuple[str, str] | None = None
    model_finished: bool = False
    approved: str | None = None
    source: str = "rules"
    briefing: str = ""


@dataclass(slots=True)
class _Directive:
    data: dict
    capability: str
    until: float
    source: str
    sector_id: str = ""


class MatchDirector:
    """Single-worker state. No game/report method awaits provider work."""

    def __init__(self, clock=time.monotonic, *, model_deadline_s=MODEL_DEADLINE_S, draw_sectors: bool | None = None):
        if not 1 <= model_deadline_s <= 15:
            raise ValueError("Director model deadline must be within 1 to 15 seconds")
        self._model_deadline_s = model_deadline_s
        self._clock = clock
        self.mode: Mode = "off"
        self.model_task: asyncio.Task | None = None
        # GODMODE_DIRECTOR_DRAW_SECTORS: the sector provider is consulted only when this is on.
        self.draw_sectors = (draw_sectors_setting(os.getenv(DRAW_SECTORS_ENV)) if draw_sectors is None
                             else bool(draw_sectors))
        self._sector_provider: SectorProvider | None = None
        self.reset()

    def set_sector_provider(self, provider: SectorProvider | None) -> None:
        """Install the draw-aware sector source, called as ``provider(terrain_id, draw)``.

        It is used only while ``draw_sectors`` is on and ``plan`` was given a draw, and only for a
        match with no Director content under another sector set. A result that is not exactly two
        valid sectors, or an exception, leaves ``SECTORS`` in force. The set chosen for a match is
        kept for the rest of that match.
        """
        if provider is not None and not callable(provider):
            raise TypeError("The sector provider must be callable or None")
        self._sector_provider = provider

    def reset(self):
        self._new_match()
        self._scope: tuple[str, str, str] | None = None
        self._runtime: DirectorRuntime | None = None
        self._available = False
        self._seen_at = 0.0
        self._mission_time: float | None = None

    def _new_match(self):
        self._invalidate_frame("match_changed")
        self._replay: deque[dict] = deque(maxlen=160)
        self._log: deque[dict] = deque(maxlen=64)
        self._proposals: dict[str, dict] = {}
        self._node_proposal: dict[str, str] = {}
        self._cursors: dict[str, tuple[str, str, str | None]] = {}
        self._ready: dict[str, float] = {}
        self._branch_until: dict[str, float] = {}
        self._visits: dict[str, int] = {}
        self._sequence = 0
        self._last_wait: tuple | None = None
        self._wait_until = 0.0
        self._last_model_at = -math.inf
        self._last_model_pick: tuple | None = None
        self._groups: dict[str, dict] = {}
        self._players: dict[int, dict] = {}
        self._counts: dict[str, int] = {}
        self._newcomers: dict[int, float] = {}
        self._guided: dict[int, float] = {}
        self._guide_ready = 0.0
        self._roster_seen = False
        self._operators: dict[str, dict] = {}
        self._intent: dict[str, float] = {}
        self._manual_attempted: set[str] = set()
        self._owned: dict[str, _Directive] = {}
        self._terminal: deque[str] = deque(maxlen=128)
        self._return: dict[str, str] = {}
        self._squad_ready: dict[str, float] = {}
        self._pending: _Directive | None = None
        self._notice: dict[str, str] = {}
        self._objectives: list[dict] = []
        self._pressure_until: dict[str, float] = {}
        self._ease_pressure = False
        # Map inputs of this match: the sector set once chosen, the reported draw and the
        # census pads of the latest plan pass, and the start of a continuous hold deferral.
        self._sector_lock: tuple[Sector, ...] | None = None
        self._sector_terrain: str | None = None
        self._provider_warned = False
        self._draw: str | None = None
        self._pads: tuple[Pad, ...] = ()
        self._hold_deferred_at: float | None = None
        self._hold_deferred_seen: float | None = None

    def _invalidate_frame(self, reason: str):
        frame = getattr(self, "_frame", None)
        if frame:
            for ident in frame.offers:
                row = self._proposals.get(ident)
                if row and (row["state"] == "available" or frame.approved == ident):
                    row.update(state="stale", reason=reason)
        self._frame: _Frame | None = None
        if self.model_task and not self.model_task.done():
            self.model_task.cancel()

    @property
    def writing(self):
        return self.mode in _MODE_WRITES and self._recent() is not None

    def hold_deferred_since(self) -> float | None:
        """The clock time since which every plan pass deferred a hold for ``hold_capacity_in_use``.

        Read-only and not part of ``view()``. None when the Director is not live, not in Assist or
        Auto (it could not take the slot it waits for), or did not defer on its latest planning pass.
        """
        seen = self._hold_deferred_seen
        if not self.writing or seen is None or self._clock() - seen >= LIVE_SECONDS:
            return None
        return self._hold_deferred_at

    def _sectors(self, terrain: str) -> tuple[Sector, ...]:
        if self._sector_lock is not None and self._sector_terrain == terrain:
            return self._sector_lock
        return SECTORS[terrain]

    def _draw_candidate(self, terrain: str) -> tuple[Sector, ...] | None:
        if not (self.draw_sectors and self._sector_provider and self._draw):
            return None
        try:
            return _checked_sectors(terrain, self._sector_provider(terrain, self._draw))
        except Exception:  # A provider defect must not stop the match; SECTORS stay in force.
            if not self._provider_warned:
                self._provider_warned = True
                log.warning("Director sector provider failed for %s draw %s; default sectors kept",
                            terrain, self._draw, exc_info=True)
            return None

    def _resolve_sectors(self, terrain: str, nodes: dict) -> None:
        """Choose the match's sector set once. Director nodes persist by sector id, so a set is
        adopted only when every sector id already used in this match belongs to it."""
        if self._sector_lock is not None and self._sector_terrain == terrain:
            return
        used = {entry.sector_id for entry in nodes.values()} | set(self._visits) | set(self._return.values())
        used.update(d.sector_id for d in self._owned.values())
        if self._pending:
            used.add(self._pending.sector_id)
        used.discard("")
        candidate = self._draw_candidate(terrain)
        if candidate and used <= {sector.id for sector in candidate}:
            self._sector_lock, self._sector_terrain = candidate, terrain
            self._invalidate_frame("sectors_changed")
        elif used and used <= {sector.id for sector in SECTORS[terrain]}:
            self._sector_lock, self._sector_terrain = SECTORS[terrain], terrain

    def _recent(self) -> DirectorRuntime | None:
        return self._runtime if self._available and self._clock() - self._seen_at < LIVE_SECONDS else None

    def accepts_source(self, world: DynamicWorldReport | None, source: str, mission_time: float | None) -> bool:
        if world is None or self._scope is None or self._scope[0] != world.session_id:
            return True
        return self._scope == (world.session_id, world.terrain_id, source) and (
            self._mission_time is None or mission_time is None or mission_time >= self._mission_time
        )

    def matches_session(self, world: DynamicWorldReport | None) -> bool:
        return bool(world and self._scope and world.session_id == self._scope[0])

    def can_observe(self, world: DynamicWorldReport | None, runtime: DirectorRuntime | None, source: str,
                    mission_time: float | None) -> bool:
        if not (world and world.calibrated and runtime and runtime.session_id == world.session_id
                and runtime.terrain_id == world.terrain_id and runtime.scenario_id == world.scenario_id
                and self.accepts_source(world, source, mission_time)):
            return False
        previous = self._runtime if self.matches_session(world) else None
        return not previous or (runtime.revision >= previous.revision and not (
            runtime.revision == previous.revision and previous.ack and runtime.ack and previous.ack != runtime.ack
        ))

    def observe(self, world: DynamicWorldReport | None, runtime: DirectorRuntime | None, state: dict,
                mission_time: float | None) -> bool:
        if world and self._scope and world.session_id != self._scope[0]:
            self.reset()
        if not self.can_observe(world, runtime, state["mission_id"], mission_time):
            self._available = False
            self._invalidate_frame("runtime_unavailable")
            self._hold_deferred_at = self._hold_deferred_seen = None
            return False
        self._scope = (world.session_id, world.terrain_id, state["mission_id"])
        self._runtime, self._available = runtime, True
        if mission_time is not None:
            self._mission_time = mission_time
        now = self._seen_at = self._clock()
        self._observe_roster(world, state, now)
        self._reconcile_directive(runtime, now)
        self._observe_assignments(runtime, now)
        return True

    def _observe_roster(self, world, state, now):
        players: dict[int, dict] = {}
        rows = state.get("players", [])
        # No identity inference from display names, advertised counts, or history.
        identities = [p["player_id"] for p in rows]
        player_count = state.get("player_count", 0)
        if 0 < player_count and len(rows) <= player_count and len(identities) == len(set(identities)):
            for p in rows:
                pos = _point(p, world)
                health = p.get("health_pct", p.get("health", 1))
                faction = p.get("faction", "").strip().upper()
                if p["player_id"] > 0 and pos and faction in _FACTIONS and health > 0:
                    players[p["player_id"]] = {"pos": pos, "faction": faction}
        self._newcomers = {pid: until for pid, until in self._newcomers.items() if pid in players and until > now}
        if self._roster_seen:
            for pid in players.keys() - self._players.keys():
                self._newcomers[pid] = now + 150
        self._guided = {pid: until for pid, until in self._guided.items() if until > now}
        self._roster_seen = self._roster_seen or bool(players)
        self._players = players
        groups: dict[str, dict] = {}
        duplicates = set()
        for unit in (*state.get("friendly_units", []), *state.get("enemy_units", [])):
            ident = unit["unit_id"]
            if (unit["unit_type"] != "infantry_squad" or not _GROUP_PATTERN.fullmatch(ident) or "veh_" in ident
                    or unit["strength"] <= 0 or unit["health_pct"] <= 0):
                continue
            if ident in groups:
                duplicates.add(ident)
            groups[ident] = {"pos": _point(unit, world), "faction": unit["faction"].strip().upper(),
                             "busy": unit["is_engaging"]}
        self._groups = {ident: g for ident, g in groups.items() if ident not in duplicates}
        self._intent = {gid: until for gid, until in self._intent.items() if gid in self._groups and until > now}
        self._manual_attempted.intersection_update(self._intent)
        self._return = {gid: sector for gid, sector in self._return.items() if gid in self._groups}
        self._squad_ready = {gid: until for gid, until in self._squad_ready.items()
                             if gid in self._groups and until > now}

    def _note(self, label, reason, source, state, sector_id=""):
        self._log.append({"at": time.time(), "label": label, "reason": reason,
                          "source": source, "state": state, "sector_id": sector_id})

    def _reconcile_directive(self, runtime: DirectorRuntime, now: float):
        pending = self._pending
        if not pending:
            return
        body = pending.data
        ack = runtime.ack
        state, reason = None, ""
        if (ack and ack.operation_id == body["operation_id"] and ack.revision == body["revision"]):
            state, reason = ack.status, ack.reason or "game_receipt"
        elif runtime.revision > body["revision"] or (runtime.revision == body["revision"] and ack):
            state, reason = "stale", "receipt_not_confirmed"
        elif now >= pending.until:
            state, reason = "stale", "receipt_timeout"
        if state is None:
            return
        action, gid = body["action"], body.get("group_id")
        if state == "applied":
            if action in ("assign", "reserve"):
                self._owned[gid] = _Directive(body, pending.capability, now + body["ttl_s"], pending.source,
                                              pending.sector_id)
            elif action == "release":
                self._owned.pop(gid, None)
                self._intent.pop(gid, None)
                self._manual_attempted.discard(gid)
        self._note(self._directive_label(action), reason, pending.source, state, pending.sector_id)
        self._pending = None

    @staticmethod
    def _directive_label(action: str) -> str:
        return {"assign": "Squad behavior", "reserve": "Operator claim", "release": "Operator release",
                "guide": "Private guidance"}[action]

    def _observe_assignments(self, runtime, now):
        self._owned = {gid: d for gid, d in self._owned.items() if gid in self._groups and d.until > now}
        for row in runtime.assignments:
            if row.state == "started":
                owned = self._owned.get(row.group_id)
                if (owned and owned.data["operation_id"] != row.operation_id
                        and runtime.revision > owned.data["revision"]):
                    del self._owned[row.group_id]
                continue
            if row.operation_id in self._terminal:
                continue
            self._terminal.append(row.operation_id)
            owned = self._owned.get(row.group_id)
            if owned and owned.data["operation_id"] == row.operation_id:
                del self._owned[row.group_id]
                if (row.role in ("guard", "investigate", "escort") and row.state in ("completed", "expired")
                        and row.group_id not in self._intent):
                    self._return[row.group_id] = owned.sector_id
            self._note("Squad assignment", row.reason or "game_outcome", "rules", row.state,
                       owned.sector_id if owned and owned.data["operation_id"] == row.operation_id else "")

    def _active_groups(self, runtime):
        return {a.group_id: a for a in runtime.assignments
                if a.state == "started" and a.operation_id not in self._terminal}

    def _lease(self, manual_groups: set[str], now: float):
        for gid in manual_groups & self._groups.keys():
            if gid not in self._intent:
                self._intent[gid] = now + _MANUAL_TTL
                self._manual_attempted.discard(gid)

    def observe_manual(self, manual_groups: set[str]):
        if self._recent():
            self._lease(manual_groups, self._clock())

    def _operator_ready(self, runtime: DirectorRuntime, gid: str) -> bool:
        active = self._active_groups(runtime).get(gid)
        owned = self._owned.get(gid)
        if owned and owned.data["action"] == "reserve":
            return True
        return bool(active and active.role == "manual")

    def _auto_controls(self, runtime: DirectorRuntime, gid: str) -> bool:
        active = self._active_groups(runtime).get(gid)
        owned = self._owned.get(gid)
        return bool((active and active.role != "manual") or (owned and owned.data["action"] == "assign"))

    def block_manual(self, manual_groups: set[str]) -> set[str]:
        runtime = self._recent()
        if not self.writing or "reserve_group" not in runtime.capabilities:
            return set()
        self._lease(manual_groups, self._clock())
        blocked = set()
        for gid in manual_groups & self._groups.keys():
            pending = self._pending
            same_pending = pending and pending.data.get("group_id") == gid and pending.until > self._clock()
            if self._operator_ready(runtime, gid):
                continue
            if same_pending and pending.data["action"] in ("assign", "reserve"):
                blocked.add(gid)
            elif (self._auto_controls(runtime, gid) and gid not in self._manual_attempted) or gid in self._operators:
                blocked.add(gid)
        return blocked

    def action(self, action: DirectorAction) -> dict:
        data = action.root
        if isinstance(data, _SetMode):
            if self.mode != data.mode:
                self._invalidate_frame("mode_changed")
                if data.mode not in _MODE_WRITES:
                    self._operators.clear()
                self.mode = data.mode
                self._wait_until, self._last_wait = 0.0, None
                self._hold_deferred_at = self._hold_deferred_seen = None
            return {"status": "applied", "mode": self.mode}
        runtime = self._recent()
        if not runtime or runtime.session_id != data.session_id:
            raise ContentError(409, "The Director session is no longer current.")
        if isinstance(data, _Approve):
            frame = self._frame
            if (self.mode != "assist" or not frame or frame.approved or self._clock() >= frame.end
                    or data.proposal_id not in frame.offers):
                raise ContentError(409, "The proposal is no longer available for approval.")
            frame.approved = data.proposal_id
            self._proposals[data.proposal_id]["state"] = "queued"
            if self.model_task and not self.model_task.done():
                self.model_task.cancel()
            return {"status": "queued", "proposal_id": data.proposal_id}
        if data.group_id not in self._groups:
            raise ContentError(409, "That group is not available in the current game report.")
        if self.mode not in _MODE_WRITES or "reserve_group" not in runtime.capabilities:
            raise ContentError(409, "Operator group control requires Assist or Auto and engine support.")
        old = self._operators.get(data.group_id)
        fields = data.model_dump(exclude={"session_id"})
        if old and old["fields"] == fields:
            return {"status": "queued", "group_id": data.group_id}
        if self._pending and all(self._pending.data.get(k) == v for k, v in fields.items()):
            return {"status": "queued", "group_id": data.group_id}
        if old is None and len(self._operators) >= 16:
            raise ContentError(429, "The group control queue is full.")
        self._operators[data.group_id] = {"fields": fields, "until": self._clock() + LIVE_SECONDS}
        self._note(self._directive_label(data.action), "operator_requested", "rules", "queued")
        return {"status": "queued", "group_id": data.group_id}

    def _safe(self, node: NodeFields, state: dict, world: DynamicWorldReport, occupied: list[NodeFields]) -> bool:
        pads = [(p, _ZONE_CLEARANCE) for other in occupied for p in _positions(other)]
        for anchor in state.get("spawn_anchors", []):
            kind = anchor["anchor_type"].lower()
            pos = _point(anchor, world)
            if pos and any(word in kind for word in ("base", "objective", "protected", "hq", "spawn")):
                pads.append((pos, max(180, min(500, anchor["tactical_radius"]) + node.radius_m)))
        for sample in state.get("terrain_samples", []):
            pos = _point(sample, world)
            if pos and sample["terrain_type"].lower() in {"water", "sea", "ocean", "no_spawn", "protected"}:
                pads.append((pos, max(55, node.radius_m)))
        # Census HQ rings, base radii and minefields, when the latest plan pass supplied them.
        pads.extend(((x, z), r + node.radius_m + _PAD_MARGIN) for x, z, r in self._pads)
        return all(_d2(point, pos) >= radius ** 2 for point in _positions(node) for pos, radius in pads)

    def _build(self, sector: Sector, other: Sector, kind: str, faction: str) -> NodeFields:
        common = {"kind": kind, "faction": faction}
        if kind == "hold_zone":
            return NodeFields(**common, x=sector.anchor[0], z=sector.anchor[1], title="Hold the relay",
                              briefing="Reach the marked zone and hold it on foot until the timer fills.",
                              radius_m=28, duration_s=25, timeout_s=540)
        if kind == "hidden_discovery":
            return NodeFields(**common, x=other.anchor[0], z=other.anchor[1], title="Missing relay notes",
                              briefing="The relay keeper left a field note here. The last pickup went unanswered.",
                              radius_m=13, duration_s=5, timeout_s=420)
        return NodeFields(**common, x=other.anchor[0], z=other.anchor[1], title="Recover the relay kit",
                          delivery_x=sector.anchor[0], delivery_z=sector.anchor[1],
                          briefing="Bring the recovered kit to the marked delivery zone.",
                          radius_m=24, duration_s=5, timeout_s=540)

    @staticmethod
    def _running(entry):
        return entry.outcome is None and entry.delivery.state in {"queued", "sent", "applied"}

    def _sync_content(self, nodes, now: float):
        # Each sector persists its last operation and first confirmed terminal
        # outcome in Dynamic World. Duplicate reports cannot unlock another child.
        self._node_proposal = {key: value for key, value in self._node_proposal.items() if key in nodes}
        for ident, entry in nodes.items():
            sector, status, outcome = entry.sector_id, entry.delivery.state, entry.outcome
            old = self._cursors.get(sector)
            current = (ident, status, outcome)
            if current == old:
                continue
            self._cursors[sector] = current
            proposal = self._proposals.get(self._node_proposal.get(ident, ""))
            label = {"hold_zone": "Hold the sector", "hidden_discovery": "Continue the sector route",
                     "recovery": "Recover and deliver"}[entry.node.kind]
            source = proposal["source"] if proposal else "rules"
            if status in {"applied", "rejected", "stale"} and (old is None or old[:2] != current[:2]):
                reason = entry.delivery.reason or "game_receipt"
                if proposal:
                    proposal.update(state=status, reason=reason)
                self._note(label, reason, source, status, sector)
            if outcome:
                self._note(label, "game_outcome", source, outcome, sector)
            if outcome != "completed" and (outcome or status in {"rejected", "stale"}):
                self._cooldown(sector, now, 90)
            elif outcome:
                if entry.node.kind in {"hold_zone", "hidden_discovery"}:
                    self._branch_until[sector] = now + 125
                if entry.node.kind != "hold_zone":
                    self._cooldown(sector, now, 85)

    def _sync_public_objectives(self, world: DynamicWorldReport, nodes):
        reported = {node.node_id: node for node in world.nodes}
        terminal = {row["id"]: row for row in self._objectives if row["state"] != "active"}
        active = []
        for ident, entry in nodes.items():
            if entry.node.kind not in {"hold_zone", "recovery"} or entry.delivery.state != "applied":
                continue
            sample = reported.get(ident)
            outcome = entry.outcome or ("active" if sample and sample.state == "active" else None)
            if outcome is None:
                continue
            row = {"id": ident, "sector_id": entry.sector_id, "kind": entry.node.kind, "state": outcome,
                   "progress_pct": 100 if outcome == "completed" else sample.progress_pct if sample else 0}
            if outcome == "active":
                active.append(row)
            else:
                terminal[ident] = row
        self._objectives = active + list(terminal.values())[-8:]

    def _update_pressure(self, world, state, intel, now):
        # These read-only signals influence the pacing of shared game beats.
        # They never change a player's difficulty or reach the model.
        points = [_point(unit, world) for unit in (*state.get("friendly_units", ()), *state.get("enemy_units", ()))
                  if unit.get("is_engaging")]
        points.extend(_point({"position": row["position"]}, world) for row in intel.get("threat_assessment", ())
                      if not row["stale"] and row["threat_score"] >= .6)
        for sector in self._sectors(world.terrain_id):
            if any(point is not None and _d2(point, sector.anchor) <= 375 ** 2 for point in points):
                self._pressure_until[sector.id] = now + 30
        difficulty = intel.get("adaptive_difficulty", {})
        pacing = intel.get("adaptive_pacing", {})
        self._ease_pressure = bool(difficulty.get("mercy_active") or difficulty.get("modifier", 1) < .8
                                   or pacing.get("enforced_lull_active"))

    def _ready_at(self, sector):
        return max(self._ready.get(sector, 0), self._pressure_until.get(sector, 0))

    def _cooldown(self, sector, now, delay):
        jitter = int(_digest(self._scope, sector, self._visits.get(sector, 0))[:4], 16) % 21
        self._ready[sector] = now + delay + jitter

    def _region(self, point, sectors):
        return min(sectors, key=lambda sector: (_d2(point, sector.anchor), sector.id)).id

    def _regions(self, world):
        sectors = self._sectors(world.terrain_id)
        regions = {sector.id: [] for sector in sectors}
        reach = 1500 if world.terrain_id == "everon" else 1100
        for player in self._players.values():
            sector = min(sectors, key=lambda s: (_d2(s.anchor, player["pos"]), s.id))
            if _d2(sector.anchor, player["pos"]) <= reach ** 2:
                regions[sector.id].append(player)
        self._counts = {key: len(values) for key, values in regions.items()}
        return regions, reach

    def _options(self, world, runtime, state, nodes, operator, unknown, unknown_active, now):
        sectors = self._sectors(world.terrain_id)
        regions, reach = self._regions(world)
        population = min(state["player_count"], len(self._players))
        capacity = 2 if population >= 6 else 1
        used = sum(self._running(entry) for entry in nodes.values())
        if not population:
            return [], "no_verified_players"
        if used >= min(capacity, _MAX_CONTENT) or used + len(operator) + unknown >= _MAX_TOTAL_CONTENT:
            return [], "content_budget_in_use"
        if not self._performance_ok(runtime) or world.revision >= MAX_REVISION:
            return [], "runtime_budget_unavailable"
        cursors = {entry.sector_id: (ident, entry) for ident, entry in nodes.items()}
        occupied = operator + [entry.node for entry in nodes.values() if self._running(entry)]
        offers = []
        hold_available = hold_slot_available(population, occupied, unknown_active)
        hold_deferred = False
        for sector in sectors:
            other = next(candidate for candidate in sectors if candidate.id != sector.id)
            ident, old = cursors.get(sector.id, (None, None))
            if old and self._running(old):
                continue
            kind = "hold_zone"
            if old and old.outcome == "completed" and now < self._branch_until.get(sector.id, 0):
                if old.node.kind == "hold_zone":
                    kind = "hidden_discovery"
                elif old.node.kind == "hidden_discovery" and "recovery" in runtime.capabilities:
                    kind = "recovery"
            if kind == "hold_zone":
                if self._ready_at(sector.id) > now or not regions[sector.id]:
                    continue
                faction = min(_FACTIONS, key=lambda f: (-sum(p["faction"] == f for p in regions[sector.id]), f))
            else:
                faction = old.node.faction
                if not any(p["faction"] == faction and min(_d2(p["pos"], sector.anchor), _d2(p["pos"], other.anchor))
                           <= reach ** 2 for p in self._players.values()):
                    continue
            node = self._build(sector, other, kind, faction)
            if kind == "hold_zone" and not hold_available:
                # Yielding the starter cannot help if permanent pads or non-hold content block this site.
                remaining = [other for other in occupied if other.kind != "hold_zone"]
                hold_deferred = hold_deferred or self._safe(node, state, world, remaining)
                continue
            if self._safe(node, state, world, occupied):
                offers.append(_Offer(sector, node, ident))
        # Follow-ups are a rules consequence, not a model's decision to unlock.
        branches = [offer for offer in offers if offer.kind != "hold_zone"]
        if branches:
            offers = branches
        offers.sort(key=lambda o: (self._visits.get(o.sector.id, 0),
                                   -int(self._counts[o.sector.id] >= 3),
                                   _digest(self._scope, o.sector.id, self._visits.get(o.sector.id, 0))))
        reason = "hold_capacity_in_use" if hold_deferred else "no_eligible_sector"
        return (offers[:1] if population == 1 or branches else offers), reason

    @staticmethod
    def _performance_ok(runtime):
        return runtime.budget.server_fps is None or runtime.budget.server_fps >= 22

    @staticmethod
    def _role_budget(runtime):
        b = runtime.budget
        return (MatchDirector._performance_ok(runtime) and 0 < b.groups_in_use <= b.group_limit
                and b.assignments_in_use < b.assignment_limit)

    async def _ask(self, frame: _Frame, payload: str, pick_model):
        try:
            async with asyncio.timeout(self._model_deadline_s):
                response = await pick_model(payload)
            result = parse_choice(response, {ident: offer.kind for ident, offer in frame.offers.items()})
        except Exception:
            result = None
        if self._frame is frame and self._clock() < frame.model_until and frame.approved is None:
            frame.model_result = result
            frame.model_finished = True

    def _record_frame(self, world, population, frame_id, offers, rule_choice) -> str:
        frame = {"frame_id": frame_id, "terrain_id": world.terrain_id, "player_count": population,
                 "offers": [offer.public(ident) for ident, offer in offers.items()], "rule_choice": rule_choice}
        self._replay.append(frame)
        return model_payload(world.terrain_id, population, frame["offers"])

    def _start_frame(self, world, state, signature, offers, now, pick_model, wait_reason):
        self._sequence += 1
        frame_id = _digest(self._scope, self._sequence)
        offers = {_digest(frame_id, option.kind, option.sector.id): option for option in offers}
        pick = next(iter(offers), "wait")
        payload = self._record_frame(world, state["player_count"], frame_id, offers, pick)
        if not offers:
            self._last_wait = signature
            label = "Waiting for an existing hold to finish" if wait_reason == "hold_capacity_in_use" else "Wait this round"
            self._note(label, wait_reason, "rules", "available")
            return
        self._last_wait = None
        frame = self._frame = _Frame(signature, offers, pick, now + _PROPOSAL_TTL, pick)
        for ident, option in offers.items():
            self._proposals[ident] = {**option.public(ident), "reason": option.reason,
                                      "source": "rules", "state": "available"}
        while len(self._proposals) > 24:
            del self._proposals[next(iter(self._proposals))]
        if (pick_model and len(offers) > 1 and now - self._last_model_at >= _MODEL_INTERVAL
                and (not self.model_task or self.model_task.done())):
            self._last_model_at = now
            frame.model_until = now + self._model_deadline_s
            self.model_task = asyncio.create_task(self._ask(frame, payload, pick_model))

    def _resolve_frame(self, frame, now) -> bool:
        if not frame.model_until or frame.approved:
            return True
        if not frame.model_finished and now < frame.model_until:
            return False
        result, deadline = frame.model_result, frame.model_until
        frame.model_until = 0
        if self.model_task and not self.model_task.done():
            self.model_task.cancel()
        if result:
            pick, brief = result
            offer = frame.offers.get(pick)
            key = (offer.kind, offer.sector.id) if offer else ("wait",)
            if key != self._last_model_pick:
                self._last_model_pick = key
                frame.pick, frame.briefing, frame.source = pick, brief, "model"
                if offer:
                    self._proposals[pick].update(source="model", reason="model_ranked_offer")
                else:
                    self._note("Wait this round", "model_abstained", "model", "available")
                return True
            reason = "model_repeated_choice"
        else:
            reason = "model_deadline" if not frame.model_finished and now >= deadline else "model_unavailable"
        self._note("Use rules selection", reason, "rules", "available")
        return True

    def plan(self, world: DynamicWorldReport, runtime: DirectorRuntime, state: dict, outbox: DynamicWorld,
             pick_model=None, *, intel: dict | None = None, draw: str | None = None,
             pads: Iterable | None = None) -> set[str]:
        """Plan and validate private content, returning only the allowed outbox IDs.

        ``draw`` is the draw Core reported for this match (``core_runtime`` facts); with draw
        sectors on and a provider installed it selects the match's sectors. ``pads`` are census
        keep-out circles (``census_pads``) for this report; they pad ``_safe`` until the next pass.
        Both default to the behaviour without census data.
        """
        now = self._clock()
        nodes = outbox.director_nodes(world)
        self._draw = draw if isinstance(draw, str) and _DRAW_ID.fullmatch(draw) else None
        self._pads = _clean_pads(pads)
        self._resolve_sectors(world.terrain_id, nodes)
        self._sync_content(nodes, now)
        self._sync_public_objectives(world, nodes)
        self._update_pressure(world, state, intel or {}, now)
        operator, unknown, unknown_active = outbox.operator_content(world)
        self._notice = {entry.sector_id: ("queued" if entry.delivery.state in {"queued", "sent"} else
                                         "active" if entry.node.kind == "hold_zone" else "follow_up")
                        for entry in nodes.values() if self._running(entry)}
        if self.mode == "off":
            self._regions(world)
        deferring = False
        if self.mode != "off" and now >= self._wait_until:
            offers, wait_reason = self._options(world, runtime, state, nodes, operator, unknown, unknown_active, now)
            deferring = wait_reason == "hold_capacity_in_use" and self.writing
            signature = (world.revision, runtime.revision, state["player_count"], tuple(sorted(runtime.capabilities)),
                         tuple((o.sector.id, o.kind, o.node.faction, o.previous) for o in offers),
                         wait_reason if not offers else "")
            frame = self._frame
            if frame and (frame.signature != signature or now >= frame.end):
                self._invalidate_frame("offer_changed" if frame.signature != signature else "offer_expired")
                frame = None
            if not frame and signature != self._last_wait:
                self._start_frame(world, state, signature, offers, now, pick_model, wait_reason)
                frame = self._frame
            if frame and self._resolve_frame(frame, now):
                selected = frame.approved if self.mode == "assist" else frame.pick if self.mode == "auto" else None
                if selected == "wait":
                    self._wait_until = now + 35
                    self._invalidate_frame("model_wait")
                elif selected:
                    offer = frame.offers[selected]
                    node = offer.node
                    source = frame.source if selected == frame.pick else "rules"
                    if source == "model" and frame.briefing and node.kind == "hold_zone":
                        node = node.model_copy(update={"briefing": node.briefing + " " + frame.briefing})
                    try:
                        ident = outbox.queue_director(world, offer.sector.id, node, expected_node=offer.previous,
                                                     recovery="recovery" in runtime.capabilities,
                                                     requires_auto=self.mode == "auto")
                    except ContentError as exc:
                        self._proposals[selected].update(state="rejected", reason="outbox_unavailable")
                        self._note(offer.label, "outbox_unavailable", source, "rejected", offer.sector.id)
                        self._last_wait = signature
                        if exc.status == 503:
                            raise
                    else:
                        self._proposals[selected].update(state="queued", source=source)
                        self._node_proposal[ident] = selected
                        self._visits[offer.sector.id] = self._visits.get(offer.sector.id, 0) + 1
                        self._notice[offer.sector.id] = "queued"
                        self._note(offer.label, "awaiting_game_receipt", source, "queued", offer.sector.id)
                    frame.approved = None
                    self._invalidate_frame("decision_resolved")
        # Continuous deferral only: any pass that did not defer, or did not plan, ends it.
        if not deferring:
            self._hold_deferred_at = self._hold_deferred_seen = None
        else:
            if self._hold_deferred_seen is None or now - self._hold_deferred_seen >= LIVE_SECONDS:
                self._hold_deferred_at = now
            self._hold_deferred_seen = now
        if not self.writing:
            return set()
        nodes = outbox.director_nodes(world)
        permitted = set()
        for ident, entry in nodes.items():
            if entry.delivery.state not in {"queued", "sent"}:
                continue
            if entry.requires_auto and self.mode != "auto":
                continue
            if entry.node.kind == "recovery" and "recovery" not in runtime.capabilities:
                continue
            if entry.delivery.state == "sent":
                permitted.add(ident)
            else:
                occupied = operator + [other.node for key, other in nodes.items() if key != ident and self._running(other)]
                if (entry.node.kind == "hold_zone" and
                    (self._pressure_until.get(entry.sector_id, 0) > now or
                     not hold_slot_available(len(self._players), occupied, unknown_active))):
                    continue
                if (self._performance_ok(runtime) and any(p["faction"] == entry.node.faction for p in self._players.values())
                    and self._safe(entry.node, state, world, occupied)):
                    permitted.add(ident)
        return permitted

    def _issue(self, runtime: DirectorRuntime, fields: dict, capability: str, now: float, sector_id="") -> dict:
        action = fields["action"]
        body = {"version": 1, "session_id": runtime.session_id, "terrain_id": runtime.terrain_id,
                "scenario_id": runtime.scenario_id, "revision": runtime.revision + 1,
                "operation_id": uuid4().hex, **fields}
        self._pending = _Directive(body, capability, now + _DIRECTIVE_WINDOW, "rules", sector_id)
        if action == "assign":
            self._squad_ready[body["group_id"]] = now + 60
        if action == "guide":
            self._guide_ready = now + 25
        self._note(self._directive_label(action), "awaiting_game_receipt", "rules", "queued", sector_id)
        return body

    def _public_guidance(self, public_nodes, sectors, population, now):
        candidates = sorted(self._players, key=lambda pid: (pid not in self._newcomers, pid))
        for pid in candidates:
            if pid in self._guided:
                continue
            player = self._players[pid]
            targets = [(ident, entry) for ident, entry in public_nodes.items()
                       if entry.node.faction == player["faction"] and entry.sector_id in sectors]
            if not targets:
                continue
            _, entry = min(targets, key=lambda row: (_d2(player["pos"], sectors[row[1].sector_id].anchor), row[0]))
            point = sectors[entry.sector_id].landmark  # Public only. The engine checks the same allowlist.
            if pid in self._newcomers and entry.node.kind != "hidden_discovery":
                kind = "rally"
            elif population == 1 and entry.node.kind == "hidden_discovery":
                kind = "solo_clue"
            elif entry.node.kind != "hidden_discovery" and sum(
                p["faction"] == player["faction"] and _d2(p["pos"], player["pos"]) <= 220 ** 2
                for p in self._players.values()
            ) >= 2:
                kind = "squad_contract"
            else:
                continue
            if _d2(point, player["pos"]) <= 1800 ** 2:
                self._guided[pid] = now + 150
                return {"action": "guide", "player_id": pid, "guide_kind": kind, "x": point[0], "z": point[1],
                        "ttl_s": 70}, entry.sector_id
        return None

    def _group_assignment(self, runtime, nodes, sectors, population, state, world, occupied):
        active = self._active_groups(runtime)
        busy = set(active) | self._owned.keys() | self._intent.keys() | self._operators.keys() | self._squad_ready.keys()
        busy_sectors = {d.sector_id for d in self._owned.values() if d.sector_id}
        busy_sectors.update(self._region(g["pos"], sectors.values()) for gid in active
                            if active[gid].role != "manual" and (g := self._groups.get(gid)) and g["pos"])
        if max(runtime.budget.assignments_in_use, len(active), len(self._owned)) >= runtime.budget.assignment_limit:
            return None
        choices = []
        for ident, entry in nodes.items():
            if entry.node.kind == "hidden_discovery" or entry.sector_id in busy_sectors:
                continue
            node = entry.node
            if entry.sector_id not in sectors:
                continue
            point = sectors[entry.sector_id].anchor
            for gid, group in self._groups.items():
                if (gid in busy or group["busy"] or not group["pos"] or group["faction"] not in _FACTIONS
                        or _d2(group["pos"], point) > 850 ** 2):
                    continue
                friendly = group["faction"] == node.faction
                if node.kind == "recovery":
                    role = "escort" if friendly else None
                else:
                    can_investigate = (population >= 6 and not self._ease_pressure
                                       and self._pressure_until.get(entry.sector_id, 0) <= self._clock())
                    role = "guard" if friendly else "investigate" if can_investigate else None
                if role in runtime.capabilities:
                    choices.append((role, gid, point, entry.sector_id, ident))
        if not choices and "return_to_reserve" in runtime.capabilities:
            active_sectors = {entry.sector_id for entry in nodes.values()}
            for gid, sector in self._return.items():
                if sector not in sectors:
                    continue
                point = sectors[sector].anchor
                group = self._groups[gid]
                if (gid not in busy and not group["busy"] and group["pos"] is not None and sector not in active_sectors
                        and sector not in busy_sectors and 75 ** 2 < _d2(group["pos"], point) <= 850 ** 2
                        and all(_d2(point, p["pos"]) > 200 ** 2 for p in self._players.values())
                        and self._safe(self._build(sectors[sector], sectors[sector], "hold_zone", "US"),
                                       state, world, occupied)):
                    choices.append(("return_to_reserve", gid, point, sector, None))
        if not choices:
            return None
        role, gid, point, sector, ident = min(choices, key=lambda c: (ROLES.index(c[0]), _digest(self._scope, c[1])))
        self._return.pop(gid, None)
        fields = {"action": "assign", "group_id": gid, "role": role, "x": point[0], "z": point[1], "ttl_s": 135}
        if role == "escort":
            fields["node_id"] = ident
        return fields, sector

    def directive(self, world: DynamicWorldReport, runtime: DirectorRuntime, state: dict, outbox: DynamicWorld,
                  manual_groups: set[str]) -> dict | None:
        now = self._clock()
        pending = self._pending
        self._lease(manual_groups, now)
        self._operators = {gid: entry for gid, entry in self._operators.items()
                           if gid in self._groups and entry["until"] > now}
        if not self.writing or runtime.revision >= MAX_REVISION:
            return None
        reported = {row.node_id: row.state for row in world.nodes}
        live = {ident: row for ident, row in outbox.director_nodes(world).items()
                if row.delivery.state == "applied" and not row.outcome and reported.get(ident) in {"active", "hidden"}}
        if pending:
            body = pending.data
            if body["revision"] != runtime.revision + 1 or pending.capability not in runtime.capabilities:
                return None  # The engine consumed the revision, or retry isn't currently negotiated.
            if body["action"] in {"assign", "guide"} and self.mode != "auto":
                return None
            gid = body.get("group_id")
            if gid and gid not in self._groups:
                return None
            if body["action"] == "assign" and (gid in self._intent or gid in self._operators
                                                 or gid in self._active_groups(runtime)):
                # Do not retry an automatic claim that the operator has since
                # superseded. Wait for its receipt or bounded uncertainty window.
                return None
            if body["action"] == "assign" and (not self._role_budget(runtime) or
                    (body["role"] != "return_to_reserve" and not any(row.sector_id == pending.sector_id
                     and row.node.kind != "hidden_discovery" for row in live.values())) or
                    (body["role"] == "escort" and ("recovery" not in runtime.capabilities or body["node_id"] not in live))):
                return None
            if body["action"] == "guide":
                player = self._players.get(body["player_id"])
                kind = body["guide_kind"]
                if (not player or _d2(player["pos"], (body["x"], body["z"])) > 1800 ** 2 or
                        (kind == "solo_clue" and state["player_count"] != 1) or not any(
                            row.sector_id == pending.sector_id and row.node.faction == player["faction"]
                            and (row.node.kind == "hidden_discovery") == (kind == "solo_clue")
                            for row in live.values()
                        )):
                    return None
            return body
        if "reserve_group" in runtime.capabilities:
            if self._operators:
                gid = next(iter(self._operators))
                fields = self._operators.pop(gid)["fields"]
                return self._issue(runtime, fields, "reserve_group", now)
            for gid in sorted(manual_groups & self._groups.keys()):
                if (gid not in self._manual_attempted and self._auto_controls(runtime, gid)
                        and not self._operator_ready(runtime, gid)):
                    self._manual_attempted.add(gid)
                    return self._issue(runtime, {"action": "reserve", "group_id": gid, "ttl_s": _MANUAL_TTL},
                                       "reserve_group", now)
        if self.mode != "auto" or not self._players or not self._performance_ok(runtime):
            return None
        sectors = {s.id: s for s in self._sectors(runtime.terrain_id)}
        population = state["player_count"]
        if "player_guidance" in runtime.capabilities and now >= self._guide_ready:
            guidance = self._public_guidance(live, sectors, population, now)
            if guidance:
                fields, sector = guidance
                return self._issue(runtime, fields, "player_guidance", now, sector)
        if self._role_budget(runtime):
            occupied, _, _ = outbox.operator_content(world)
            eligible = {key: row for key, row in live.items() if row.node.kind != "recovery"
                        or "recovery" in runtime.capabilities}
            assignment = self._group_assignment(runtime, eligible, sectors, len(self._players), state, world, occupied)
            if assignment:
                fields, sector = assignment
                return self._issue(runtime, fields, fields["role"], now, sector)
        return None

    def view(self) -> dict:
        runtime = self._recent()
        now = self._clock()
        if self._frame and now >= self._frame.end:
            self._invalidate_frame("offer_expired")
        live, sectors, groups = None, [], []
        if runtime:
            live = {**runtime.model_dump(include={"session_id", "terrain_id", "scenario_id", "capabilities"}),
                    "budget": runtime.budget.model_dump(exclude_none=True)}
            sectors = [{"id": s.id, "label": s.label, "x": s.center[0], "z": s.center[1],
                        "phase": self._notice.get(s.id, "cooldown" if self._ready_at(s.id) > now else "ready"),
                        "players": self._counts.get(s.id, 0),
                        "cooldown_s": max(0, math.ceil(self._ready_at(s.id) - now))}
                       for s in self._sectors(runtime.terrain_id)]
            latest = {a.group_id: a for a in runtime.assignments if a.state != "started"}
            latest.update(self._active_groups(runtime))
            for gid in sorted(self._groups):
                row = latest.get(gid)
                groups.append({"group_id": gid, "label": gid, "role": row.role if row else "",
                               "state": row.state if row else "available",
                               "seconds_remaining": math.ceil(row.seconds_remaining) if row else 0})
        proposals = list(reversed(self._proposals.values()))
        if self._frame:
            preferred = self._frame.pick
            proposals.sort(key=lambda row: (row["id"] not in self._frame.offers, row["id"] != preferred))
        return {"mode": self.mode, "live": live, "sectors": sectors,
                "proposals": proposals, "groups": groups, "log": list(reversed(self._log)),
                "objectives": self._objectives if runtime else []}

    def replay(self) -> dict:
        return {"schema_version": 1, "frames": list(self._replay)}
