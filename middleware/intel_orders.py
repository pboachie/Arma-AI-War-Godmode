"""Scoped admin map orders for reported Core-owned infantry groups."""

import math
import re
import time
from collections import OrderedDict, deque
from collections.abc import Iterable
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from dynamic_world import ContentError, DynamicWorldReport, LIVE_SECONDS
from terrain_maps import TERRAINS


_GROUP_ID = r"^[a-zA-Z0-9_.:-]{1,64}$"
ORDER_TYPES = ("move", "defend", "patrol")
MAX_QUEUED = 12
DISPATCH_PER_REPORT = 4
MAX_NATIVE_AI_TRACKS = 64
# A native track this close to a living keeper post is the post itself seen by the
# tracker, not native strength (DESIGN.md 11.1 risk 11).
EXCLUDE_RADIUS_M = 60.0
MAX_EXCLUDE_POINTS = 256


def _exclusion(points: Iterable | None) -> tuple[tuple[float, float], ...]:
    """Finite (x, z) pairs from ``points``; malformed entries are skipped."""
    out = []
    for point in points or ():
        if len(out) >= MAX_EXCLUDE_POINTS:
            break
        if not isinstance(point, (tuple, list)) or len(point) != 2:
            continue
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in point):
            continue
        try:
            x, z = map(float, point)
        except OverflowError:
            continue
        if math.isfinite(x) and math.isfinite(z):
            out.append((x, z))
    return tuple(out)


class NativeAITrack(BaseModel):
    """Match-local stock AI observation. A track ID is not a squad command ID."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    track_id: str = Field(pattern=r"^native_ai_[1-9][0-9]{0,9}$")
    side: Literal["friendly", "enemy"]
    faction: Literal["US", "USSR", "FIA"]
    position: list[float] = Field(min_length=3, max_length=3)


class CoreMapIntel(BaseModel):
    """Read-only report scope for the two supported explicit Core missions."""
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    version: Literal[1]
    session_id: str = Field(pattern=r"^core_[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$")
    terrain_id: Literal["everon"]
    scenario_id: Literal["ai_war_everon", "relay_rush"]
    bounds: list[float] = Field(min_length=4, max_length=4)
    tracks: list[NativeAITrack] = Field(max_length=MAX_NATIVE_AI_TRACKS)

    @field_validator("bounds")
    @classmethod
    def _registered_extent(cls, value: list[float]) -> list[float]:
        if any(abs(actual - expected) > 0.5 for actual, expected in zip(value, TERRAINS["everon"].extent)):
            raise ValueError("Bounds do not match the registered Everon map")
        return value

    def map_scope(self) -> dict:
        return {"session_id": self.session_id, "terrain_id": self.terrain_id, "calibrated": True}


class _OrderTarget(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    session_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.-]+$")
    terrain_id: Literal["everon", "arland"]
    order: Literal["move", "defend", "patrol"]
    x: float = Field(ge=0, le=12800)
    z: float = Field(ge=0, le=12800)


class MapOrder(_OrderTarget):
    group_id: str = Field(pattern=_GROUP_ID)


class MapOrders(_OrderTarget):
    """One destination for several groups; the batch is queued whole or not at all."""

    group_ids: list[Annotated[str, Field(pattern=_GROUP_ID)]] = Field(min_length=1, max_length=MAX_QUEUED)

    @field_validator("group_ids")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Group identifiers must be unique")
        return value


class IntelOrders:
    """No model dependency. Dispatches only in the matching game's SITREP reply."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._report: DynamicWorldReport | None = None
        self._seen = 0.0
        self._native_ai_tracks: list[dict] | None = None
        self._native_live: dict | None = None
        self._native_seen = 0.0
        self._last_native_session: str | None = None
        self._retired_native_sessions: deque[str] = deque(maxlen=16)
        self._groups: set[str] = set()
        self._orders: OrderedDict[str, dict] = OrderedDict()

    @staticmethod
    def _scope(report: DynamicWorldReport | None) -> tuple[str, str] | None:
        return (report.session_id, report.terrain_id) if report else None

    def _expire(self, scope):
        now = self._clock()
        for row in self._orders.values():
            if row["state"] == "queued" and (row["scope"] != scope or now >= row["expires_at"]):
                row["state"] = "stale"

    @staticmethod
    def _bounded_tracks(terrain: str, tracks: list[NativeAITrack],
                        exclude: tuple[tuple[float, float], ...] = ()) -> list[dict]:
        min_x, min_z, max_x, max_z = TERRAINS[terrain].extent
        bounded = {}
        for track in tracks:
            x, _, z = track.position
            if not (min_x <= x <= max_x and min_z <= z <= max_z) or (x == 0 and z == 0):
                continue
            if any(math.hypot(x - px, z - pz) <= EXCLUDE_RADIUS_M for px, pz in exclude):
                continue
            bounded.setdefault(track.track_id, track.model_dump())
        return list(bounded.values())

    def observe(self, report: DynamicWorldReport | None, state: dict,
                native_ai_tracks: list[NativeAITrack] | None = None, *,
                core_map_intel: CoreMapIntel | None = None, exclude_points: Iterable = ()):
        """``exclude_points`` are the living keeper posts as (x, z): native tracks within
        ``EXCLUDE_RADIUS_M`` of one are dropped before they are served."""
        exclude = _exclusion(exclude_points)
        previous_scope = self._scope(self._recent())
        self._report = report if report and report.calibrated else None
        self._groups = set()
        self._native_ai_tracks = None
        self._native_live = None
        scope = self._scope(self._report)
        # A late report must not revive a queue whose live telemetry had lapsed,
        # even if no dashboard polled during the gap.
        self._expire(scope if scope == previous_scope else None)
        if self._report is None:
            # This capability cannot make squads, authoring, or Director controls
            # live. Only a calibrated Dynamic World report can open writes.
            if report is None and core_map_intel is not None:
                ident = core_map_intel.session_id
                if ident in self._retired_native_sessions:
                    return
                if self._last_native_session and ident != self._last_native_session:
                    self._retired_native_sessions.append(self._last_native_session)
                self._last_native_session = ident
                self._native_live = core_map_intel.map_scope()
                self._native_seen = self._clock()
                self._native_ai_tracks = self._bounded_tracks(core_map_intel.terrain_id, core_map_intel.tracks,
                                                              exclude)
            return
        if self._last_native_session:
            self._retired_native_sessions.append(self._last_native_session)
            self._last_native_session = None
        self._seen = self._clock()
        if native_ai_tracks is not None:
            self._native_ai_tracks = self._bounded_tracks(self._report.terrain_id, native_ai_tracks, exclude)
        # The two sets come from Core's SquadManager. On Conflict, VehicleManager
        # entries are appended to enemy_units with unit_type=vehicle, not squads.
        for unit in state.get("friendly_units", []) + state.get("enemy_units", []):
            group = unit.get("unit_id", "")
            if (unit.get("unit_type") == "infantry_squad" and re.fullmatch(_GROUP_ID, group)
                    and "veh_" not in group and unit.get("strength", 0) > 0 and unit.get("health_pct", 0) > 0):
                self._groups.add(group)

    def reset(self):
        self._report = None
        self._native_ai_tracks = None
        self._native_live = None
        self._last_native_session = None
        self._retired_native_sessions.clear()
        self._groups.clear()
        self._orders.clear()

    def _recent(self):
        return self._report if self._clock() - self._seen < LIVE_SECONDS else None

    def queue(self, order: MapOrder) -> dict:
        return self._queue(order, [order.group_id])[0]

    def queue_many(self, orders: MapOrders) -> list[dict]:
        return self._queue(orders, orders.group_ids)

    def _queue(self, order: _OrderTarget, group_ids: list[str]) -> list[dict]:
        """Validate every group before storing any row."""
        live = self._recent()
        scope = self._scope(live)
        if scope != (order.session_id, order.terrain_id):
            raise ContentError(409, "The selected terrain is not the current verified match.")
        if not self._groups.issuperset(group_ids):
            raise ContentError(409, "That group is not available in the latest Core report.")
        min_x, min_z, max_x, max_z = TERRAINS[order.terrain_id].extent
        # Core lays out its circuit 150 m around the requested patrol center.
        pad = 150 if order.order == "patrol" else 1
        if not (min_x + pad <= order.x <= max_x - pad and min_z + pad <= order.z <= max_z - pad):
            raise ContentError(422, "Place the entire destination or patrol circuit inside the map.")
        self._expire(scope)
        queued = [row for row in self._orders.values() if row["state"] == "queued"]
        if any(row["group_id"] in group_ids for row in queued):
            raise ContentError(409, "That group already has a queued map order.")
        if len(queued) + len(group_ids) > MAX_QUEUED:
            raise ContentError(429, "The map order queue is full.")
        target = order.model_dump(exclude={"group_id", "group_ids"})
        created = self._clock()
        # Later groups wait for their dispatch wave. They still expire on any
        # gap in the matching game reports, regardless of these deadlines.
        rows = [{"id": uuid4().hex, **target, "group_id": group_id, "state": "queued", "scope": scope,
                 "expires_at": created + LIVE_SECONDS * (1 + (len(queued) + index) // DISPATCH_PER_REPORT)}
                for index, group_id in enumerate(group_ids)]
        while len(self._orders) + len(rows) > 30:
            old = next(key for key, other in self._orders.items() if other["state"] != "queued")
            del self._orders[old]
        for row in rows:
            self._orders[row["id"]] = row
        return [self._public(row) for row in rows]

    def queued_groups(self, report: DynamicWorldReport) -> set[str]:
        if report is not self._recent():
            return set()
        self._expire(self._scope(report))
        return {row["group_id"] for row in self._orders.values() if row["state"] == "queued"}

    def recent_manual_groups(self, report: DynamicWorldReport) -> set[str]:
        if report is not self._recent():
            return set()
        now, scope = self._clock(), self._scope(report)
        return {row["group_id"] for row in self._orders.values() if row["scope"] == scope
                and row["state"] == "dispatched" and now - row["sent_at"] < LIVE_SECONDS}

    def take(self, report: DynamicWorldReport, blocked_groups: set[str] = frozenset()) -> list[dict]:
        if report is not self._recent():
            return []
        scope = self._scope(report)
        self._expire(scope)
        commands = []
        for row in self._orders.values():
            if row["state"] != "queued":
                continue
            if row["group_id"] not in self._groups:
                row["state"] = "unavailable"
                continue
            if row["group_id"] in blocked_groups:
                continue
            row["state"] = "dispatched"
            row["sent_at"] = self._clock()
            commands.append({"command_type": row["order"], "unit_id": row["group_id"],
                             "target_position": f'{row["x"]:.1f},0,{row["z"]:.1f}',
                             "parameters": "", "narrative": "", "reasoning": ""})
            if len(commands) >= DISPATCH_PER_REPORT:
                break
        return commands

    @staticmethod
    def _public(row: dict) -> dict:
        return {key: value for key, value in row.items() if key not in ("scope", "expires_at", "sent_at")}

    def view(self) -> dict:
        live = self._recent()
        scope = self._scope(live)
        self._expire(scope)
        native_live = self._native_live if self._clock() - self._native_seen < LIVE_SECONDS else None
        return {
            "live": {"session_id": live.session_id, "terrain_id": live.terrain_id,
                     "groups": sorted(self._groups), "orders": ORDER_TYPES} if live else None,
            "orders": [self._public(row) for row in list(self._orders.values())[-12:][::-1]],
            **({"native_live": native_live} if native_live else {}),
            **({"native_ai_tracks": self._native_ai_tracks}
               if (live or native_live) and self._native_ai_tracks is not None else {}),
        }
