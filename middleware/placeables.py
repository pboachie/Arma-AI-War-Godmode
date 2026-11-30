"""Session-scoped Game Master library and dedicated-server placement receipts."""

from collections import deque
from typing import Annotated, Literal
import secrets
import time

from pydantic import BaseModel, ConfigDict, Field, model_validator


PAGE_SIZE = 48
MAX_ENTRIES = 12288
LIVE_FOR = 15.0
JOB_TTL = 30.0
MAX_JOBS = 24
Kind = Literal["vehicle", "unit", "squad", "prop", "component"]
Instance = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{16,64}$")]
RequestId = Annotated[str, Field(pattern=r"^[a-f0-9]{24}$")]
Coord = Annotated[float, Field(ge=-1000000, le=1000000, allow_inf_nan=False)]
Resource = Annotated[str, Field(max_length=320)]


class PlacementError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CatalogEntry(StrictModel):
    kind: Kind
    name: Annotated[str, Field(min_length=1, max_length=140)]
    resource: Resource
    source: Annotated[str, Field(max_length=100)]

    @model_validator(mode="after")
    def check_resource(self):
        if self.kind == "component":
            if self.resource:
                raise ValueError("Components must not be represented as world prefabs")
        elif (len(self.resource) < 22 or not self.resource.startswith("{")
              or self.resource[17] != "}" or not self.resource.lower().endswith(".et")
              or any(ch not in "0123456789abcdefABCDEF" for ch in self.resource[1:17])
              or any(ord(ch) < 32 for ch in self.resource)):
            raise ValueError("Expected a qualified entity prefab")
        return self


class PlacementReceipt(StrictModel):
    request_id: RequestId
    status: Literal["placed", "rejected"]
    detail: Annotated[str, Field(max_length=160)] = ""


class CatalogFrame(StrictModel):
    instance: Instance
    map_id: Literal["", "everon", "arland"] = ""
    world: Annotated[str, Field(max_length=320)] = ""
    bounds: list[Coord] = Field(max_length=4, default_factory=list)
    total: int = Field(ge=0, le=MAX_ENTRIES)
    offset: int = Field(ge=-1, le=MAX_ENTRIES)
    entries: list[CatalogEntry] = Field(max_length=PAGE_SIZE, default_factory=list)
    results: list[PlacementReceipt] = Field(max_length=1, default_factory=list)
    limited: bool = False

    @model_validator(mode="after")
    def check_frame(self):
        if self.bounds and (len(self.bounds) != 4 or self.bounds[0] >= self.bounds[2] or self.bounds[1] >= self.bounds[3]):
            raise ValueError("Invalid terrain bounds")
        if self.offset == -1:
            if self.entries:
                raise ValueError("Heartbeat cannot contain entries")
        elif (self.offset + len(self.entries) > self.total
              or (self.offset < self.total and not self.entries)
              or (self.total == 0 and self.offset != 0)):
            raise ValueError("Invalid catalog page")
        return self


class LibraryQuery(StrictModel):
    query: Annotated[str, Field(max_length=120)] = ""
    kind: Kind | Literal[""] = ""
    offset: int = Field(ge=0, le=MAX_ENTRIES, default=0)


class PlacementRequest(StrictModel):
    instance: Instance
    asset_id: int = Field(ge=0, lt=MAX_ENTRIES, strict=True)
    x: Coord
    z: Coord
    yaw: float = Field(ge=0, lt=360, allow_inf_nan=False, default=0)


class PlaceableLibrary:
    """Owned by one middleware instance. Call on the server's event loop."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.retired = deque(maxlen=32)
        self.clear()

    def clear(self):
        self.instance = ""
        self.meta = None
        self.entries = []
        self.seen = set()
        self.counts = {}
        self.heard_at = None
        self.jobs = {}

    def announce(self, instance: str | None) -> bool:
        if not instance or instance in self.retired:
            return False
        if instance != self.instance:
            if self.instance:
                self.retired.append(self.instance)
            self.clear()
            self.instance = instance
        return True

    def _live(self):
        return self.heard_at is not None and self.clock() - self.heard_at < LIVE_FOR

    def _complete(self):
        return self.meta is not None and len(self.entries) == self.meta["total"]

    def _expire(self):
        deadline = self.clock() - JOB_TTL
        for job in self.jobs.values():
            if job["created"] <= deadline:
                if job["status"] == "queued":
                    job.update(status="expired", detail="The game did not pick up this placement.")
                elif job["status"] == "delivered":
                    job.update(status="unconfirmed", detail="The game did not confirm placement. Check its server log before retrying.")

    def sync(self, frame: CatalogFrame) -> dict:
        if not self.instance or frame.instance != self.instance:
            raise PlacementError(409, "Wait for an authenticated report from the current game.")
        meta = frame.model_dump(include={"total", "map_id", "world", "bounds", "limited"})
        if self.meta is None and frame.offset == 0:
            self.meta = meta
        elif self.meta is not None and meta != self.meta:
            raise PlacementError(409, "The catalog changed without a new game session.")
        if frame.offset == len(self.entries) and frame.offset >= 0 and self.meta is not None:
            keys = [(item.kind, item.resource or item.name) for item in frame.entries]
            if len(set(keys)) != len(keys) or self.seen.intersection(keys):
                raise PlacementError(422, "Duplicate catalog entry")
            self.seen.update(keys)
            for item in frame.entries:
                record = item.model_dump()
                record["asset_id"] = len(self.entries)
                record["placeable"] = item.kind != "component"
                record["_search"] = " ".join((item.name, item.resource, item.source)).casefold()
                self.entries.append(record)
                self.counts[item.kind] = self.counts.get(item.kind, 0) + 1

        self.heard_at = self.clock()
        self._expire()
        for result in frame.results:
            job = self.jobs.get(result.request_id)
            if job and job["status"] in ("delivered", "unconfirmed"):
                job.update(status=result.status, detail=result.detail)
        reply = {"next_offset": -1 if self._complete() else len(self.entries)}
        if not self._complete():
            return reply
        for job in self.jobs.values():
            if job["status"] == "delivered":  # One in flight per game, never replay a lost reply.
                break
            if job["status"] == "queued":
                job["status"] = "delivered"
                reply.update({k: job[k] for k in ("request_id", "asset_id", "x", "z", "yaw")})
                break
        return reply

    def view(self) -> dict:
        self._expire()
        state = ("waiting" if self.heard_at is None else "offline" if not self._live()
                 else "ready" if self._complete() else "indexing")
        return {
            "state": state, "instance": self.instance,
            "complete": self._complete(), "indexed": len(self.entries),
            **(self.meta or {"total": 0, "map_id": "", "world": "", "bounds": [], "limited": False}),
            "counts": dict(self.counts),
            "placements": [
                {k: job[k] for k in ("request_id", "name", "status", "detail", "x", "z", "yaw")}
                for job in reversed(self.jobs.values())
            ][:8],
        }

    def search(self, query: LibraryQuery) -> dict:
        words = query.query.casefold().split()[:12]
        matches = [row for row in self.entries if (not query.kind or row["kind"] == query.kind)
                   and all(word in row["_search"] for word in words)]
        matches.sort(key=lambda row: (row["name"].casefold(), row["resource"], row["asset_id"]))
        page = matches[query.offset:query.offset + PAGE_SIZE]
        return {**self.view(), "matched": len(matches),
                "items": [{k: v for k, v in row.items() if k != "_search"} for row in page]}

    def queue(self, request: PlacementRequest) -> dict:
        if (request.instance != self.instance or not self._live() or not self._complete()
                or not self.meta["bounds"]):
            raise PlacementError(409, "Wait for the selected game's current catalog and terrain.")
        if request.asset_id >= len(self.entries) or not self.entries[request.asset_id]["placeable"]:
            raise PlacementError(422, "This selection is not a placeable asset.")
        x0, z0, x1, z1 = self.meta["bounds"]
        if not (x0 <= request.x < x1 and z0 <= request.z < z1):
            raise PlacementError(422, "Pick a position inside the selected terrain.")
        self._expire()
        while len(self.jobs) >= MAX_JOBS:
            old = next((k for k, v in self.jobs.items() if v["status"] not in ("queued", "delivered")), None)
            if old is None:
                raise PlacementError(429, "The selected game's placement queue is full.")
            del self.jobs[old]
        request_id = secrets.token_hex(12)
        self.jobs[request_id] = {
            **request.model_dump(exclude={"instance"}), "request_id": request_id,
            "name": self.entries[request.asset_id]["name"], "status": "queued", "detail": "",
            "created": self.clock(),
        }
        return {"request_id": request_id, "status": "queued"}
