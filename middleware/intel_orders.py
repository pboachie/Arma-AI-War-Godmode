"""Scoped admin map orders for reported Core-owned infantry groups."""

import re
import time
from collections import OrderedDict
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from dynamic_world import ContentError, DynamicWorldReport, LIVE_SECONDS
from terrain_maps import TERRAINS


_GROUP_ID = r"^[a-zA-Z0-9_.:-]{1,64}$"
ORDER_TYPES = ("move", "defend", "patrol")


class MapOrder(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    session_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.-]+$")
    terrain_id: Literal["everon", "arland"]
    group_id: str = Field(pattern=_GROUP_ID)
    order: Literal["move", "defend", "patrol"]
    x: float = Field(ge=0, le=12800)
    z: float = Field(ge=0, le=12800)


class IntelOrders:
    """No model dependency. Dispatches only in the matching game's SITREP reply."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._report: DynamicWorldReport | None = None
        self._seen = 0.0
        self._groups: set[str] = set()
        self._orders: OrderedDict[str, dict] = OrderedDict()

    @staticmethod
    def _scope(report: DynamicWorldReport | None) -> tuple[str, str] | None:
        return (report.session_id, report.terrain_id) if report else None

    def _expire(self, scope):
        now = self._clock()
        for row in self._orders.values():
            if row["state"] == "queued" and (row["scope"] != scope or now - row["created"] >= LIVE_SECONDS):
                row["state"] = "stale"

    def observe(self, report: DynamicWorldReport | None, state: dict):
        self._report = report if report and report.calibrated else None
        self._groups = set()
        self._expire(self._scope(self._report))
        if self._report is None:
            return
        self._seen = self._clock()
        # The two sets come from Core's SquadManager. On Conflict, VehicleManager
        # entries are appended to enemy_units with unit_type=vehicle, not squads.
        for unit in state.get("friendly_units", []) + state.get("enemy_units", []):
            group = unit.get("unit_id", "")
            if (unit.get("unit_type") == "infantry_squad" and re.fullmatch(_GROUP_ID, group)
                    and "veh_" not in group and unit.get("strength", 0) > 0 and unit.get("health_pct", 0) > 0):
                self._groups.add(group)

    def reset(self):
        self._report = None
        self._groups.clear()
        self._orders.clear()

    def _recent(self):
        return self._report if self._clock() - self._seen < LIVE_SECONDS else None

    def queue(self, order: MapOrder) -> dict:
        live = self._recent()
        scope = self._scope(live)
        if scope != (order.session_id, order.terrain_id):
            raise ContentError(409, "The selected terrain is not the current verified match.")
        if order.group_id not in self._groups:
            raise ContentError(409, "That group is not available in the latest Core report.")
        min_x, min_z, max_x, max_z = TERRAINS[order.terrain_id].extent
        # Core lays out its circuit 150 m around the requested patrol center.
        pad = 150 if order.order == "patrol" else 1
        if not (min_x + pad <= order.x <= max_x - pad and min_z + pad <= order.z <= max_z - pad):
            raise ContentError(422, "Place the entire destination or patrol circuit inside the map.")
        self._expire(scope)
        queued = [row for row in self._orders.values() if row["state"] == "queued"]
        if any(row["group_id"] == order.group_id for row in queued):
            raise ContentError(409, "That group already has a queued map order.")
        if len(queued) >= 12:
            raise ContentError(429, "The map order queue is full.")
        row = {"id": uuid4().hex, **order.model_dump(), "state": "queued", "scope": scope,
               "created": self._clock()}
        while len(self._orders) >= 30:
            old = next(key for key, other in self._orders.items() if other["state"] != "queued")
            del self._orders[old]
        self._orders[row["id"]] = row
        return self._public(row)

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
                and row["state"] == "dispatched" and now - row["created"] < LIVE_SECONDS}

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
            commands.append({"command_type": row["order"], "unit_id": row["group_id"],
                             "target_position": f'{row["x"]:.1f},0,{row["z"]:.1f}',
                             "parameters": "", "narrative": "", "reasoning": ""})
            if len(commands) >= 4:
                break
        return commands

    @staticmethod
    def _public(row: dict) -> dict:
        return {key: value for key, value in row.items() if key not in ("scope", "created")}

    def view(self) -> dict:
        live = self._recent()
        scope = self._scope(live)
        self._expire(scope)
        return {
            "live": {"session_id": live.session_id, "terrain_id": live.terrain_id,
                     "groups": sorted(self._groups), "orders": ORDER_TYPES} if live else None,
            "orders": [self._public(row) for row in list(self._orders.values())[-12:][::-1]],
        }
