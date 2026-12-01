"""Census mirror and the sites route logic for the Core opening runtime (Core 1.0.15 and later).

Core enumerates the sites it can read from the running world (bases, stock patrol spawn
points, authored opening posts, side-operation sites, spawn anchors) and uploads them in
pages through ``POST /api/game-master/sites``. The middleware answers each frame with a
cursor and, once it holds every enumerated row, with batches of probes: atlas candidates
that Core runs through its static validator and answers with verdict rows. A probe is a
question; nothing is spawned by a probe. Section numbers in comments are the opening wire
contract's (docs/OPENING_PROTOCOL.md): 5 the sites route, 8 the fold, 9.4 row kinds.

This module holds that exchange for every paired game session:

* pairing and the route's answers (409 unknown instance or session, 413 oversized body,
  422 malformed frame), paging with the server-driven cursor, at most 48 rows a frame and
  1,024 enumerated rows a session. The frame ``offset`` is one cursor over enumerated and
  verdict rows together, bounded 0 to 1,048,576 (contract errata E5): :func:`parse_frame`
  applies that bound, so the route should parse bodies with it;
* the census digest of contract 8, checked against the mirrored rows;
* probe batching with ``probe_seq`` (at most 24 probes a reply and 512 new probes a
  session; a probe the mirror already holds a verdict for is answered from memory and
  not counted), hold candidates first on stock Conflict so the starter objective can be
  issued before the plan;
* the verdict store and the usable-set queries the planner, the starter keeper and the
  supply-route rules read;
* Relay Rush active points reported in ``spawn_anchors``, kept as keep-clear circles for
  the session;
* the mirror file ``opening_state/census-<terrain>-<scenario>.json``: enumerated rows keyed
  by the census digest (shared by every world of one game build and addon set) and the
  verdicts and probe state of the most recent sessions.

The middleware never gets ahead of Core's batch counter. Core accepts a batch only when its
``probe_seq`` is one more than the last batch it answered, answers a lower one from memory
and ignores a higher one, and drops a probe past its own 512 without a row. A batch number
therefore advances only on evidence: a verdict row tagged with that number. A batch that
gets no row at all is retried while Core shows it is idle (a header-only frame), alternating
between the next number and the one after it, so a batch Core consumed without answering
and a reply Core never received both recover; after a bounded number of stalls the batch is
given up and counted. A probe that a consumed batch did not answer goes back to the queue a
bounded number of times: a middleware that lost its mirror numbers its first batches below
Core's counter, Core answers those from memory only, and each such batch moves the number up.
A header-only frame does not always mean Core is idle: the game runtime also sends one when
its loop re-opens while probes are still being validated. So a started batch closes only
after two header frames with no row of it between them, and rows of an earlier batch reset
the wait of the next one (Core takes a new batch only after the last is answered in full).

Calls run on the server's event loop and never await. Nothing here reads the clock, calls a
model or holds a player identifier, name or position. A missing, corrupt or unwritable
mirror file never fails the route: the census then lives in memory.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Callable, Iterable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

import opening_wire as wire
from opening_wire import Probe, SitesFrame, Zone

__all__ = [
    "CensusError", "Verdict", "OpeningCensus",
    "parse_frame", "flags_usable", "hold_circle_clear", "is_usable", "relay_anchor_points",
    "BODY_LIMIT", "ROW_CAP", "STATE_DIRNAME",
]

log = logging.getLogger("godmode.opening.census")

# ── Constants (contract 5) ──

BODY_LIMIT = 64 * 1024                       # 5.1: sites route body limit (413 above it)
PAGE_ROWS = wire.MAX_SITES_PER_FRAME         # 48 rows a frame
ROW_CAP = wire.MAX_ENUMERATED                # 1,024 enumerated rows a session (errata E5: enumerated rows only)
CURSOR_MAX = 1_048_576                        # errata E5: bound of the frame offset (enumerated plus verdict rows)
PROBES_PER_REPLY = wire.MAX_PROBES_PER_REPLY  # 24
NEW_PROBE_CAP = wire.MAX_NEW_PROBES           # 512 new probes a session
HQ_RING_M = 300                               # 5.3: hold circle centre at least 300 + r + 5 m from every HQ-capable base
HOLD_MARGIN_M = 5
RELAY_KEEP_CLEAR_M = 150                      # DESIGN 2.2: a Relay Rush active point keeps a 150 m circle clear
ANCHOR_MERGE_M = 1.0                          # the same active point reported again; a distinct point keeps its own circle
MAX_ANCHORS = 32                              # Relay Rush has ten relay and uplink points
MAX_SESSIONS = 4                              # sessions kept in memory (one game, a few world restarts)
SAVED_SESSIONS = 2                            # sessions kept in each mirror file
MAX_MISMATCHES = 2                            # digest checks that may fail before the census stops re-paging
MAX_IDLE = 6                                  # idle frames an unanswered batch waits before it is renumbered
STARTED_IDLE = 2                              # idle frames, with no row of it between, that close a started batch
MAX_STALLS = 4                                # renumberings before a batch is given up
SEQ_MAX = wire.INT32_MAX - 2                  # highest probe_seq taken as evidence (the next two numbers stay 32-bit)
MAX_RETRIES = 8                               # times one probe goes back to the queue after a batch closed without it

STATE_DIRNAME = "opening_state"
SCHEMA_VERSION = 1

ENUMERATED_KINDS = frozenset({"base", "native_spawn", "post_authored", "side_op", "anchor"})
PROBE_KIND = "probe"
RELAY_SCENARIO = "relay_rush"
HOLD_FIRST_SCENARIO = "conflict"              # stock Conflict (Arland): the starter hold is probed first
_USE_ORDER = ("post", "waypoint", "vehicle", "hold")


class CensusError(Exception):
    """A refused sites frame. ``status`` is the route's answer: 409, 413 or 422."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True, slots=True)
class Verdict:
    """One census row as the middleware keeps it.

    For a probe verdict (``kind`` ``probe``, ``src`` ``probe``) the coordinates are the point
    Core resolved, possibly relocated by ``off`` metres (flag 2048), and ``use`` is the
    probe's use. ``r`` is the hold radius the middleware asked for on a ``hold`` verdict
    (Core reports 0 on verdict rows) and 0 on other verdicts. Enumerated rows (``src``
    ``game``) carry the base or side-operation radius in ``r``, the descriptive bits only in
    ``flags``, and an empty ``use``; they are reference data and never usable plan sites.
    """

    site_id: str
    kind: str
    src: str
    x: float
    y: float
    z: float
    r: int
    flags: int
    reason: str
    use: str
    off: int

    def has(self, bit: int) -> bool:
        return bool(self.flags & bit)

    @property
    def enumerated(self) -> bool:
        return self.kind != PROBE_KIND


# ── Pure rules ──

_NAV = wire.FLAG_NAV_OK | wire.FLAG_NAV_UNRESOLVED


def flags_usable(flags: int, use: str) -> bool:
    """The flag rule of contract 5.3 for one probe use.

    ``post`` and ``waypoint``: bits 1, 2, 4 and 32 set, 128, 256, 512 and 1024 clear, and 8
    or 16 set. ``hold``: the same without bit 32 and without bit 128 (the hold circle,
    :func:`hold_circle_clear`, replaces it). ``vehicle``: bits 256 and 1024 are ignored.
    An unknown use gets the strictest rule, as Core applies it."""
    if use not in wire.PROBE_USES:
        use = "post"
    if type(flags) is not int or flags < 0:
        return False
    needed = wire.FLAG_IN_BOUNDS | wire.FLAG_DRY | wire.FLAG_SLOPE_OK
    if use != "hold":
        needed |= wire.FLAG_CLEAR
    if flags & needed != needed or not flags & _NAV or flags & wire.FLAG_ON_STRUCTURE:
        return False
    if use != "hold" and flags & wire.FLAG_IN_HQ_RING:
        return False
    if use != "vehicle" and flags & (wire.FLAG_NATIVE_NEAR | wire.FLAG_HAZARD_PROP):
        return False
    return True


def hold_circle_clear(x: float, z: float, r: int, hq_bases: Iterable[Verdict]) -> bool:
    """A hold circle's centre is at least 300 + ``r`` + 5 m from every HQ-capable base (5.3)."""
    limit = HQ_RING_M + max(int(r), 0) + HOLD_MARGIN_M
    return all(math.hypot(x - base.x, z - base.z) >= limit for base in hq_bases)


def is_usable(verdict: Verdict, hq_bases: Iterable[Verdict] = ()) -> bool:
    """A probe verdict is usable for its own ``use`` when its reason is empty and its flags
    pass :func:`flags_usable`; a ``hold`` verdict must also clear the hold circle around the
    census's HQ-capable bases. Enumerated rows are never usable. Never looser than Core,
    which also requires the empty reason."""
    if (verdict.kind != PROBE_KIND or verdict.src != "probe"
            or verdict.use not in wire.PROBE_USES or verdict.reason != ""):
        return False
    if not flags_usable(verdict.flags, verdict.use):
        return False
    if verdict.use == "hold":
        return hold_circle_clear(verdict.x, verdict.z, verdict.r, hq_bases)
    return True


class _CursorFrame(SitesFrame):
    """``opening_wire.SitesFrame`` with the frame offset bound of contract errata E5: the
    offset is one per-session cursor over enumerated and verdict rows, 0 to 1,048,576
    (-1 for a header-only frame). Every other rule is the base model's."""

    offset: Annotated[int, Field(ge=-1, le=CURSOR_MAX)]


def parse_frame(body: bytes | bytearray | str | dict) -> SitesFrame:
    """Read a sites frame from the request body (or an already decoded object).

    Raises :class:`CensusError` 413 for a body above 64 KiB and 422 for anything that is not
    a valid frame: bad JSON, a value out of bounds, more than 48 rows, a duplicate
    (``site_id``, ``use``) in one page, rows on a header-only frame (the rules of
    ``opening_wire.SitesFrame``, with the offset bound of errata E5)."""
    # A model can be mutated after validation. Keep the public model and raw-body paths
    # subject to the same page rules (including the E5 override).
    value: object = body.model_dump(warnings=False) if isinstance(body, SitesFrame) else body
    if isinstance(body, (bytes, bytearray, str)):
        if len(body) > BODY_LIMIT:
            raise CensusError(413, "The sites frame is larger than 64 KiB.")
        try:
            if isinstance(body, str) and len(body.encode("utf-8")) > BODY_LIMIT:
                raise CensusError(413, "The sites frame is larger than 64 KiB.")
            value = json.loads(body)
        except (ValueError, RecursionError):
            raise CensusError(422, "The sites frame is not valid JSON.") from None
    if not isinstance(value, dict):
        raise CensusError(422, "The sites frame is malformed.")
    try:
        return _CursorFrame.model_validate(value)
    except (ValidationError, ValueError, TypeError):
        raise CensusError(422, "The sites frame is malformed.") from None


def relay_anchor_points(spawn_anchors: object) -> list[tuple[float, float]]:
    """The (x, z) of every spawn anchor in a report's ``spawn_anchors`` list, for
    :meth:`OpeningCensus.observe_relay_anchors`. On ``relay_rush`` the scenario reports
    exactly its active relay and uplink points there. Accepts dicts or objects with a
    ``position`` of [x, y, z]; skips anything without a finite position, and a position
    within 1 m of the origin on both axes, which is the report model's default for a
    missing or non-finite position (the server's own rule for player positions)."""
    points: list[tuple[float, float]] = []
    if not isinstance(spawn_anchors, (list, tuple)):
        return points
    for anchor in spawn_anchors[:256]:
        position = anchor.get("position") if isinstance(anchor, dict) else getattr(anchor, "position", None)
        if not isinstance(position, (list, tuple)) or len(position) < 3:
            continue
        x, z = position[0], position[2]
        if _map_point(x, z):
            points.append((float(x), float(z)))
    return points


def _finite_metres(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and abs(value) <= wire.METRES_MAX)


def _map_point(x: object, z: object) -> bool:
    """Finite metres, and not within 1 m of the origin on both axes (a missing position)."""
    return _finite_metres(x) and _finite_metres(z) and (abs(x) > 1.0 or abs(z) > 1.0)


# ── Session state ──

Key = tuple[str, str]   # (site_id, use)


@dataclass
class _Batch:
    seq: int
    keys: list[Key]
    pending: set[Key]
    started: bool = False      # a verdict row tagged with ``seq`` arrived: Core consumed this batch
    idle: int = 0              # header-only frames seen while nothing of this batch arrived
    stalls: int = 0            # times the batch was renumbered after MAX_IDLE idle frames


@dataclass
class _Session:
    session_id: str
    instance: str
    terrain: str
    scenario: str
    order: int
    enum_total: int = -1                 # the frame's ``enumerated``; -1 before any frame
    reported_digest: int = 0             # the frame's ``digest``; 0 until Core finished enumerating
    rows: list[Verdict] = field(default_factory=list)   # enumerated rows in received order
    row_ids: set[str] = field(default_factory=set)
    complete: bool = False
    digest: int = 0                      # the verified digest
    digest_order: str = ""               # "sorted" (contract order) once verified
    mismatches: int = 0
    gave_up: bool = False
    cursor: int = 0                      # Core's upload cursor seen in frames: max(offset + rows), errata E5
    verdicts: dict[Key, Verdict] = field(default_factory=dict)
    asked: dict[Key, Probe] = field(default_factory=dict)
    queue: list[Key] = field(default_factory=list)
    batch: _Batch | None = None
    floor_seq: int = 0                   # highest probe_seq any verdict row carried: Core consumed it
    last_sent_seq: int = 0
    new_probes: int = 0
    refused: int = 0
    ignored: int = 0
    stalled: int = 0
    retries: dict[Key, int] = field(default_factory=dict)
    anchors: list[tuple[float, float]] = field(default_factory=list)

    def reset_rows(self) -> None:
        self.rows = []
        self.row_ids = set()
        self.complete = False
        self.digest = 0
        self.digest_order = ""

    def held_all(self) -> bool:
        return self.enum_total >= 0 and len(self.rows) == self.enum_total

    def unanswered(self) -> int:
        """Probes asked in this session that have no verdict and are no longer being asked
        (given up after their retries or a stalled batch). Derived, so a verdict that Core
        delivers after the middleware gave up on it is counted as answered."""
        waiting = set(self.queue)
        if self.batch is not None:
            waiting |= self.batch.pending
        return sum(1 for key in self.asked if key not in self.verdicts and key not in waiting)

    def hq_bases(self) -> list[Verdict] | None:
        if not self.complete:
            return None
        return [row for row in self.rows if row.kind == "base" and row.flags & wire.FLAG_HQ_CAPABLE]


# ── Mirror file models (lax on load: JSON floats and ints; every list bounded) ──

class _Saved(BaseModel):
    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)


_SiteText = Annotated[str, Field(pattern=r"^[a-z0-9_]{3,40}$")]
_CodeText = Annotated[str, Field(pattern=r"^[a-z0-9_]{0,40}$")]
_Coord = Annotated[float, Field(ge=-wire.METRES_MAX, le=wire.METRES_MAX)]
_Count = Annotated[int, Field(ge=0, le=wire.INT32_MAX)]


class _SavedRow(_Saved):
    site_id: _SiteText
    kind: _CodeText
    src: _CodeText
    x: _Coord
    y: _Coord
    z: _Coord
    r: Annotated[int, Field(ge=0, le=wire.MAX_ZONE_RADIUS)]
    flags: _Count
    reason: _CodeText
    use: _CodeText
    off: Annotated[int, Field(ge=0, le=40)]

    def verdict(self) -> Verdict:
        return Verdict(self.site_id, self.kind, self.src, self.x, self.y, self.z, self.r, self.flags,
                       self.reason, self.use, self.off)


class _SavedProbe(_Saved):
    site_id: _SiteText
    x: _Coord
    z: _Coord
    use: _CodeText
    r: Annotated[int, Field(ge=0, le=wire.MAX_ZONE_RADIUS)]


class _SavedBatch(_Saved):
    seq: Annotated[int, Field(ge=1, le=wire.INT32_MAX)]
    keys: list[tuple[_SiteText, _CodeText]] = Field(max_length=PROBES_PER_REPLY)
    pending: list[tuple[_SiteText, _CodeText]] = Field(max_length=PROBES_PER_REPLY)
    started: bool = False
    idle: _Count = 0
    stalls: _Count = 0


class _SavedSession(_Saved):
    session_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
    instance: Annotated[str, Field(pattern=r"^(?:[a-zA-Z0-9_-]{16,64})?$")] = ""
    enum_total: Annotated[int, Field(ge=-1, le=ROW_CAP)] = -1
    reported_digest: _Count = 0
    complete: bool = False
    mismatches: _Count = 0
    gave_up: bool = False
    cursor: Annotated[int, Field(ge=0, le=CURSOR_MAX + PAGE_ROWS)] = 0
    verdicts: list[_SavedRow] = Field(default_factory=list, max_length=NEW_PROBE_CAP)
    asked: list[_SavedProbe] = Field(default_factory=list, max_length=NEW_PROBE_CAP)
    queue: list[tuple[_SiteText, _CodeText]] = Field(default_factory=list, max_length=NEW_PROBE_CAP)
    batch: _SavedBatch | None = None
    floor_seq: _Count = 0
    last_sent_seq: _Count = 0
    new_probes: _Count = 0
    refused: _Count = 0
    unanswered: _Count = 0
    ignored: _Count = 0
    stalled: _Count = 0
    retries: list[tuple[_SiteText, _CodeText, Annotated[int, Field(ge=1, le=MAX_RETRIES)]]] = Field(
        default_factory=list, max_length=NEW_PROBE_CAP)
    anchors: list[tuple[_Coord, _Coord]] = Field(default_factory=list, max_length=MAX_ANCHORS)


class _SavedMirror(_Saved):
    schema_version: Annotated[int, Field(ge=SCHEMA_VERSION, le=SCHEMA_VERSION)]
    terrain: _CodeText
    scenario: _CodeText
    digest: _Count = 0
    digest_order: _CodeText = ""
    enumerated: Annotated[int, Field(ge=0, le=ROW_CAP)] = 0
    rows: list[_SavedRow] = Field(default_factory=list, max_length=ROW_CAP)
    sessions: list[_SavedSession] = Field(default_factory=list, max_length=SAVED_SESSIONS)


@dataclass
class _Mirror:
    """What one mirror file holds in memory: the verified enumerated rows of one digest
    and the saved sessions not yet restored."""
    digest: int = 0
    digest_order: str = ""
    rows: list[Verdict] = field(default_factory=list)
    saved: dict[str, _SavedSession] = field(default_factory=dict)
    persist: bool = True


def _row_dict(row: Verdict) -> dict:
    return {"site_id": row.site_id, "kind": row.kind, "src": row.src, "x": row.x, "y": row.y, "z": row.z,
            "r": row.r, "flags": row.flags, "reason": row.reason, "use": row.use, "off": row.off}


def _row_verdict(row: wire.SiteRow) -> Verdict:
    return Verdict(row.site_id, row.kind, row.src, float(row.x), float(row.y), float(row.z), row.r, row.flags,
                   row.reason, row.use, row.off)


class OpeningCensus:
    """The census mirror of every paired session. One instance per middleware process.

    ``state_dir`` is the middleware state directory (``GODMODE_STATE_DIR``); the mirror files
    live in its ``opening_state`` subdirectory (a ``state_dir`` already named
    ``opening_state`` is used as it is). ``read_json`` and ``write_json`` have the shape of the
    server's ``_read_state_json`` and ``_write_state_json``.
    """

    def __init__(self, state_dir: Path, read_json: Callable[[Path], dict],
                 write_json: Callable[[Path, dict], bool]) -> None:
        state_dir = Path(state_dir)
        self._dir = state_dir if state_dir.name == STATE_DIRNAME else state_dir / STATE_DIRNAME
        self._read = read_json
        self._write = write_json
        self._sessions: dict[str, _Session] = {}
        self._instances: dict[str, str] = {}        # instance -> session_id
        self._retired: list[str] = []               # instances whose session was retired or replaced
        self._mirrors: dict[tuple[str, str], _Mirror] = {}
        self._order = 0
        self._store = "ok"

    # ── Pairing ──

    def path_for(self, terrain_id: str, scenario_id: str) -> Path:
        return self._dir / f"census-{terrain_id}-{scenario_id}.json"

    def pair(self, instance: str, session_id: str, terrain_id: str, scenario_id: str) -> None:
        """Bind a game instance (the bridge ``pickup_id``) to its Core session. Called on every
        authenticated stage-``full`` report; frames are accepted only from a paired instance
        for its paired session. A session keeps its state when Core's bridge re-mints its
        instance; an instance that reports another terrain or scenario is retired."""
        if not (_matches(_INSTANCE, instance) and _matches(_SESSION, session_id)
                and _matches(_IDENTITY, terrain_id) and _matches(_IDENTITY, scenario_id)):
            return
        if instance in self._retired:
            return
        session = self._sessions.get(session_id)
        if session is not None and (session.terrain, session.scenario) != (terrain_id, scenario_id):
            # A session id is minted once per world: another identity is not the same world. The
            # session is dropped and this instance retired (its frames answer 409 from now on).
            self._drop_session(session_id)
            self._retire_instance(instance)
            self._save(session.terrain, session.scenario)
            return
        previous = self._instances.get(instance)
        if previous is not None and previous != session_id:
            old = self._sessions.get(previous)
            if old is not None and (old.terrain, old.scenario) != (terrain_id, scenario_id):
                self._retire_instance(instance)
                old.instance = ""
                return
            if old is not None:
                old.instance = ""            # the instance moved on; the old session no longer owns it
        if session is None:
            session = self._open_session(instance, session_id, terrain_id, scenario_id)
        if session.instance != instance:
            if session.instance:
                self._retire_instance(session.instance)
            session.instance = instance
        self._instances[instance] = session_id
        self._order += 1
        session.order = self._order

    def retire(self, session_id: str) -> None:
        """Forget a session (a new ``session_id`` replaced it). Its instance gets 409 from now
        on. The enumerated rows stay in the mirror file, keyed by their digest."""
        session = self._sessions.get(session_id)
        if session is None:
            return
        self._drop_session(session_id)
        self._save(session.terrain, session.scenario)

    def _open_session(self, instance: str, session_id: str, terrain: str, scenario: str) -> _Session:
        mirror = self._mirror(terrain, scenario)
        self._order += 1
        session = _Session(session_id=session_id, instance=instance, terrain=terrain, scenario=scenario,
                           order=self._order)
        saved = mirror.saved.pop(session_id, None)
        if saved is not None:
            self._restore(session, saved, mirror)
        self._sessions[session_id] = session
        while len(self._sessions) > MAX_SESSIONS:
            oldest = min(self._sessions.values(), key=lambda item: item.order)
            self._drop_session(oldest.session_id)
        return session

    def _drop_session(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return
        if session.instance:
            self._retire_instance(session.instance)
        mirror = self._mirrors.get((session.terrain, session.scenario))
        if mirror is not None:
            mirror.saved.pop(session_id, None)

    def _retire_instance(self, instance: str) -> None:
        self._instances.pop(instance, None)
        if instance not in self._retired:
            self._retired.append(instance)
            del self._retired[:-32]

    def _gate(self, frame: SitesFrame) -> _Session:
        session_id = self._instances.get(frame.instance)
        if session_id is None:
            raise CensusError(409, "Wait for an authenticated full report from the current game.")
        if frame.session_id != session_id:
            raise CensusError(409, "The sites frame belongs to another session than the paired report.")
        session = self._sessions.get(session_id)
        if session is None:
            raise CensusError(409, "The paired session was retired.")
        if (frame.terrain_id, frame.scenario_id) != (session.terrain, session.scenario):
            raise CensusError(409, "The terrain or scenario changed within the instance.")
        return session

    # ── The sites route ──

    def accept_frame(self, frame: SitesFrame | dict | bytes | bytearray | str) -> dict:
        """Take one sites frame and return the reply of contract 5.4. Raises only
        :class:`CensusError` (409, 413, 422)."""
        frame = parse_frame(frame)
        session = self._gate(frame)

        enumerated: list[wire.SiteRow] = []
        verdicts: list[wire.SiteRow] = []
        for row in frame.sites:
            if row.kind == PROBE_KIND:
                if row.src == "game":
                    raise CensusError(422, "A probe verdict is not an enumerated game row.")
                verdicts.append(row)
            elif verdicts:
                raise CensusError(422, "Enumerated rows come before verdict rows in a frame.")
            else:
                if row.use or row.src == "probe":
                    raise CensusError(422, "An enumerated row is not a probe verdict.")
                enumerated.append(row)
        boundary = frame.offset + len(enumerated)
        if enumerated and boundary > frame.enumerated:
            raise CensusError(422, "The page reaches past the enumerated row count.")
        if verdicts and (boundary < frame.enumerated or not frame.probe_seq):
            raise CensusError(422, "Verdicts must follow the enumeration and name a probe batch.")
        if not verdicts and (enumerated or frame.offset == -1) and frame.probe_seq:
            raise CensusError(422, "Enumeration and header-only frames do not name a probe batch.")

        # Check the entire page before changing even the header. Replays can overlap rows
        # already held, but cannot rewrite them or sneak in a duplicate in the fresh tail.
        changed_header = self._header_changed(session, frame)
        if enumerated:
            held = [] if changed_header else session.rows
            held_ids = set() if changed_header else session.row_ids
            fresh = self._fresh_rows(held, held_ids, frame.offset, enumerated)
        else:
            fresh = []
        dirty = self._note_header(session, frame, changed_header)
        session.rows.extend(fresh)
        session.row_ids.update(row.site_id for row in fresh)
        if not session.complete and session.reported_digest:
            dirty |= self._adopt_mirror(session)
        if not session.complete and not session.gave_up and session.held_all() and session.reported_digest:
            dirty |= self._verify(session)
        if verdicts:
            dirty |= self._record_verdicts(session, frame.probe_seq, verdicts)
        if frame.offset >= 0:
            session.cursor = max(session.cursor, frame.offset + len(frame.sites))
        else:
            dirty |= self._idle(session)

        reply, formed = self._reply(session)
        if dirty or formed:
            self._save(session.terrain, session.scenario)
        return reply

    @staticmethod
    def _header_changed(session: _Session, frame: SitesFrame) -> bool:
        return session.enum_total != frame.enumerated or bool(
            frame.digest and session.reported_digest and frame.digest != session.reported_digest)

    def _note_header(self, session: _Session, frame: SitesFrame, changed_header: bool) -> bool:
        changed = False
        if changed_header:
            if session.enum_total >= 0 or session.rows:
                log.warning("[Census] enumeration changed within a session (%s rows, digest %s); re-paging",
                            frame.enumerated, frame.digest)
            session.reset_rows()
            session.enum_total = frame.enumerated
            session.mismatches = 0
            session.gave_up = False
            session.reported_digest = 0
            changed = True
        if frame.digest and frame.digest != session.reported_digest:
            session.reported_digest = frame.digest
            changed = True
        return changed

    def _adopt_mirror(self, session: _Session) -> bool:
        """Every world of one game build and addon set enumerates the same rows: a mirror file
        whose digest equals the reported one completes the session without paging."""
        mirror = self._mirror(session.terrain, session.scenario)
        if (not mirror.digest or mirror.digest != session.reported_digest
                or len(mirror.rows) != session.enum_total
                or session.rows != mirror.rows[:len(session.rows)]):
            return False
        session.rows = list(mirror.rows)
        session.row_ids = {row.site_id for row in session.rows}
        return self._verify(session)

    @staticmethod
    def _fresh_rows(held: list[Verdict], held_ids: set[str], offset: int,
                    rows: list[wire.SiteRow]) -> list[Verdict]:
        """Check the overlap and return only the contiguous new tail; ask for gaps in the reply."""
        start = len(held) - offset
        if start < 0:
            return []
        received = [_row_verdict(row) for row in rows]
        overlap = received[:start]
        if overlap != held[offset:offset + len(overlap)]:
            raise CensusError(422, "A repeated census page changed a held row.")
        fresh = received[start:]
        ids = [row.site_id for row in fresh]
        if len(set(ids)) != len(ids) or any(site in held_ids for site in ids):
            raise CensusError(422, "Duplicate site_id in the census.")
        previous = held[-1].site_id if held else ""
        if ids and (previous >= ids[0] or any(a >= b for a, b in zip(ids, ids[1:]))):
            raise CensusError(422, "Enumerated rows must be in ascending ASCII site_id order.")
        unknown = sorted({row.kind for row in fresh if row.kind not in ENUMERATED_KINDS})
        if unknown:
            log.info("[Census] enumerated rows of unknown kind %s kept for the digest", ",".join(unknown))
        return fresh

    def _verify(self, session: _Session) -> bool:
        pairs = [(row.site_id, row.kind) for row in session.rows]
        expected = session.reported_digest
        if wire.census_digest(pairs) != expected:
            session.mismatches += 1
            if session.mismatches >= MAX_MISMATCHES:
                session.gave_up = True
                log.error("[Census] digest %s does not match the mirrored rows after %s uploads; paging stopped",
                          expected, session.mismatches)
            else:
                log.warning("[Census] digest %s does not match the mirrored rows; re-paging", expected)
                session.reset_rows()
            return True
        session.complete = True
        session.digest = expected
        session.digest_order = "sorted"
        mirror = self._mirror(session.terrain, session.scenario)
        mirror.digest, mirror.digest_order, mirror.rows = expected, "sorted", list(session.rows)
        return True

    def _record_verdicts(self, session: _Session, probe_seq: int, rows: list[wire.SiteRow]) -> bool:
        changed = False
        evidence = False
        batch = session.batch
        for row in rows:
            key = (row.site_id, row.use)
            if row.src != "probe":
                session.ignored += 1        # a future source is not a Core validator receipt
                continue
            evidence = True
            probe = session.asked.get(key)
            if probe is None:
                session.ignored += 1        # not asked in this session (or the state was lost)
                continue
            # Static verdicts are immutable for the world. Even an old batch replayed from
            # Core's memory cannot replace a verdict or change its requested hold radius.
            verdict = replace(_row_verdict(row), kind=PROBE_KIND,
                              r=probe.r)
            if key not in session.verdicts:
                session.verdicts[key] = verdict
                changed = True
            if key in session.queue:
                session.queue.remove(key)
                changed = True
            if batch is not None and key in batch.pending:
                batch.pending.discard(key)
                changed = True
        if evidence:
            if session.floor_seq < probe_seq <= SEQ_MAX:
                session.floor_seq = probe_seq
                changed = True
            if batch is not None:
                if probe_seq == batch.seq:
                    # Core is answering this batch: any idle frame seen so far was Core's loop
                    # re-opening while it validated, not Core being done with it.
                    if not batch.started or batch.idle:
                        batch.started, batch.idle = True, 0
                        changed = True
                elif not batch.started and batch.seq <= session.floor_seq:
                    # Core already consumed this number: the batch waits for the next one.
                    batch.seq, batch.idle, batch.stalls = session.floor_seq + 1, 0, 0
                    changed = True
                elif not batch.started and probe_seq < batch.seq and (batch.idle or batch.stalls):
                    # Core is still sending rows of an earlier batch, so it cannot take this one
                    # yet: the wait is not a stall (Core takes a new batch only when the last one
                    # is answered in full).
                    batch.idle, batch.stalls = 0, 0
                    changed = True
        if batch is not None and not batch.pending:
            # Answered in full. An unstarted batch whose probes were all answered under other
            # numbers consumed no number and is dropped; the next batch reuses its number.
            session.batch = None
            changed = True
        return changed

    def _idle(self, session: _Session) -> bool:
        """A header-only frame. Core sends one when its loop had ended (it has nothing more to
        send) and also when the loop re-opens while it is still validating (the runtime's own
        header frame, after a closed loop). A started batch is therefore closed only after
        ``STARTED_IDLE`` header frames with no row of it in between."""
        batch = session.batch
        if batch is None:
            return False
        if batch.started:
            batch.idle += 1
            if batch.idle < STARTED_IDLE:
                return True
            missing = [key for key in batch.keys if key in batch.pending and key not in session.verdicts]
            again = [key for key in missing if session.retries.get(key, 0) < MAX_RETRIES]
            for key in again:
                session.retries[key] = session.retries.get(key, 0) + 1
            self._queue_front(session, [key for key in again if key not in session.queue])
            session.batch = None
            return True
        batch.idle += 1
        if batch.idle < MAX_IDLE:
            return True
        batch.idle = 0
        batch.stalls += 1
        if batch.stalls >= MAX_STALLS:
            log.warning("[Census] probe batch %s got no verdict after %s attempts; given up", batch.seq, batch.stalls)
            session.stalled += 1
            session.batch = None
            return True
        # Either Core never received this number (send it again) or consumed it without a row
        # (send the next one): alternate between the two until a verdict row says which.
        batch.seq = session.floor_seq + 2 if batch.seq == session.floor_seq + 1 else session.floor_seq + 1
        return True

    @staticmethod
    def _queue_front(session: _Session, keys: list[Key]) -> None:
        """Put retried probes at the front of the queue. On stock Conflict hold probes stay ahead
        of every other probe, retried or not (the starter objective is probed first)."""
        if session.scenario != HOLD_FIRST_SCENARIO:
            session.queue[:0] = keys
            return
        holds = [key for key in keys if key[1] == "hold"]
        others = [key for key in keys if key[1] != "hold"]
        at = next((i for i, queued in enumerate(session.queue) if queued[1] != "hold"), len(session.queue))
        session.queue[at:at] = others
        session.queue[:0] = holds

    def _reply(self, session: _Session) -> tuple[dict, bool]:
        """The reply, and whether the probe state changed (a batch formed or renumbered)."""
        if session.complete or session.gave_up or session.held_all():
            next_offset = -1
        else:
            next_offset = len(session.rows)
        batch, formed = self._batch_to_send(session) if next_offset == -1 else (None, False)
        probes = [session.asked[key] for key in batch.keys] if batch is not None else []
        try:
            reply = wire.sites_reply(next_offset, batch.seq if batch is not None else 0, probes)
        except ValueError:
            log.exception("[Census] could not build the probe batch; dropped")
            session.batch = None
            return wire.sites_reply(next_offset, 0, []), True
        if batch is not None and session.last_sent_seq != batch.seq:
            session.last_sent_seq = batch.seq
            formed = True
        return reply, formed

    def _batch_to_send(self, session: _Session) -> tuple[_Batch | None, bool]:
        """The batch to attach (an unanswered one again, or a new one from the queue), and
        whether a new batch was formed."""
        batch = session.batch
        if batch is not None and batch.started:
            return None, False
        if batch is not None:
            # Core has not taken this batch (no row carries its number), so it is sent again
            # without the probes that were answered meanwhile under another number.
            trimmed = [key for key in batch.keys if key in batch.pending and key not in session.verdicts]
            if trimmed == batch.keys:
                return batch, False
            if trimmed:
                batch.keys, batch.pending = trimmed, set(trimmed)
                return batch, True
            session.batch = None
        keys: list[Key] = []
        while session.queue and len(keys) < PROBES_PER_REPLY:
            key = session.queue.pop(0)
            if key not in session.verdicts:
                keys.append(key)
        if not keys:
            return None, False
        session.batch = _Batch(seq=session.floor_seq + 1, keys=keys, pending=set(keys))
        return session.batch, True

    # ── Probes ──

    def wants_pages(self, session_id: str, reported_digest: int | None = None) -> bool:
        """Whether the sync should carry ``sites: 1``: the census is not complete (and has not
        given up), probes wait, or a batch is unanswered (``sites: 0`` would strand it).
        ``reported_digest`` (``core_opening.census.digest``) re-opens a census whose verified
        digest differs from the game's."""
        session = self._sessions.get(session_id)
        if session is None:
            return False
        if reported_digest and session.complete and reported_digest != session.digest:
            return True
        if not session.complete and not session.gave_up:
            return True
        return bool(session.queue or session.batch)

    def queue_probes(self, session_id: str, probes: list[Probe]) -> None:
        """Queue atlas candidates for Core's validator. A probe whose (site, use) has a verdict,
        is queued or is in flight is answered from memory and not counted. At most 512 new
        probes a session; the rest are refused and counted. On stock Conflict hold probes go
        ahead of every other queued probe, so the starter objective can be issued first."""
        session = self._sessions.get(session_id)
        if session is None:
            return
        changed = False
        hold_first = session.scenario == HOLD_FIRST_SCENARIO
        for probe in probes:
            if not isinstance(probe, Probe):
                session.ignored += 1
                continue
            key = (probe.site_id, probe.use)
            if key in session.verdicts or key in session.asked:
                continue
            if session.new_probes >= NEW_PROBE_CAP:
                session.refused += 1
                changed = True
                continue
            session.asked[key] = probe
            session.new_probes += 1
            if hold_first and probe.use == "hold":
                at = next((i for i, queued in enumerate(session.queue) if queued[1] != "hold"), len(session.queue))
                session.queue.insert(at, key)
            else:
                session.queue.append(key)
            changed = True
        if changed:
            self._save(session.terrain, session.scenario)

    def known(self, session_id: str, use: str | None = None) -> set[str]:
        """Site ids already asked in this session (answered, queued or in flight), for one use
        or for any; the planner's ``known`` set for ``candidate_probes``."""
        session = self._sessions.get(session_id)
        if session is None:
            return set()
        return {site for site, probe_use in session.asked if use is None or probe_use == use}

    def probe_budget(self, session_id: str) -> int:
        """New probes this session may still ask."""
        session = self._sessions.get(session_id)
        return 0 if session is None else max(NEW_PROBE_CAP - session.new_probes, 0)

    # ── Queries ──

    def usable(self, session_id: str, use: str) -> dict[str, Verdict]:
        """Probe verdicts of this session usable for ``use`` (exactly that use), keyed by site id
        in site id order. Hold verdicts need the complete census (the hold circle is measured
        from its HQ-capable bases)."""
        session = self._sessions.get(session_id)
        if session is None or use not in wire.PROBE_USES:
            return {}
        hq = session.hq_bases()
        if use == "hold" and hq is None:
            return {}
        found: dict[str, Verdict] = {}
        for (site, probe_use), verdict in sorted(session.verdicts.items()):
            if probe_use == use and is_usable(verdict, hq or ()):
                found[site] = verdict
        return found

    def verdict(self, session_id: str, site_id: str, use: str | None = None) -> Verdict | None:
        """The verdict for ``site_id``: for ``use`` when given, otherwise the first of post,
        waypoint, vehicle and hold; otherwise, in a complete census, the enumerated row of that
        id (a base or an authored post), so a census position can be looked up for any site."""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if use is not None:
            return session.verdicts.get((site_id, use))
        for probe_use in _USE_ORDER:
            found = session.verdicts.get((site_id, probe_use))
            if found is not None:
                return found
        if session.complete and site_id in session.row_ids:
            return next(row for row in session.rows if row.site_id == site_id)
        return None

    def digest(self, session_id: str) -> int:
        """The verified census digest (equal to Core's), 0 until the census is complete."""
        session = self._sessions.get(session_id)
        return session.digest if session is not None and session.complete else 0

    def complete(self, session_id: str) -> bool:
        session = self._sessions.get(session_id)
        return session is not None and session.complete

    def side_op_sites(self, session_id: str) -> dict[str, tuple[float, float, float]]:
        """Side-operation sites of a complete census: census site id (``sop_<id>``) -> (x, z, r)."""
        return {row.site_id: (row.x, row.z, float(row.r)) for row in self._enumerated(session_id, "side_op")}

    def bases(self, session_id: str) -> list[Verdict]:
        """Base rows of a complete census in site id order (flags 4096 HQ-capable, 8192 control point)."""
        return self._enumerated(session_id, "base")

    def _enumerated(self, session_id: str, kind: str) -> list[Verdict]:
        session = self._sessions.get(session_id)
        if session is None or not session.complete:
            return []
        return sorted((row for row in session.rows if row.kind == kind), key=lambda row: row.site_id)

    # ── Relay Rush ──

    def observe_relay_anchors(self, session_id: str, anchors: list[tuple[float, float]]) -> None:
        """On ``relay_rush`` keep every reported active point as a 150 m keep-clear circle for
        the session (the private keep-clear file may be missing; the game's own report is not).
        Ignored on every other scenario, whose spawn anchors are authored roadblocks."""
        session = self._sessions.get(session_id)
        if session is None or session.scenario != RELAY_SCENARIO:
            return
        changed = False
        for point in anchors:
            if not isinstance(point, (tuple, list)) or len(point) != 2:
                continue
            x, z = point
            if not _map_point(x, z):
                continue
            x, z = round(float(x), 1), round(float(z), 1)
            if any(math.hypot(x - ax, z - az) <= ANCHOR_MERGE_M for ax, az in session.anchors):
                continue
            if len(session.anchors) >= MAX_ANCHORS:
                break
            session.anchors.append((x, z))
            changed = True
        if changed:
            session.anchors.sort()
            self._save(session.terrain, session.scenario)

    def keep_clear(self, session_id: str) -> list[Zone]:
        """The session's Relay Rush active points as ``keep_clear`` policy circles of 150 m."""
        session = self._sessions.get(session_id)
        if session is None:
            return []
        return [Zone("keep_clear", x, z, RELAY_KEEP_CLEAR_M) for x, z in session.anchors]

    # ── Summary ──

    def summary(self, session_id: str) -> dict:
        """Flat scalars for the exchange's view and the readiness check. No positions."""
        session = self._sessions.get(session_id)
        if session is None:
            return {"state": "unpaired", "terrain": "", "scenario": "", "digest": 0, "enumerated": 0, "rows": 0,
                    "complete": False, "digest_order": "", "bases": 0, "native_spawns": 0, "authored_posts": 0,
                    "side_ops": 0, "anchors": 0, "verdicts": 0, "usable_post": 0, "usable_hold": 0,
                    "usable_vehicle": 0, "usable_waypoint": 0, "queued": 0, "in_flight": 0, "probe_seq": 0,
                    "confirmed_seq": 0, "new_probes": 0, "new_probes_left": NEW_PROBE_CAP, "refused": 0,
                    "unanswered": 0, "ignored": 0, "stalled": 0, "keep_clear": 0, "store": self._store}
        if session.complete:
            state = "complete"
        elif session.gave_up:
            state = "mismatch"
        elif session.enum_total < 0:
            state = "waiting"
        else:
            state = "paging"
        kinds = {kind: 0 for kind in ("base", "native_spawn", "post_authored", "side_op", "anchor")}
        for row in session.rows:
            if row.kind in kinds:
                kinds[row.kind] += 1
        mirror = self._mirrors.get((session.terrain, session.scenario))
        return {
            "state": state, "terrain": session.terrain, "scenario": session.scenario,
            "digest": session.digest if session.complete else 0,
            "enumerated": max(session.enum_total, 0), "rows": len(session.rows), "complete": session.complete,
            "digest_order": session.digest_order,
            "bases": kinds["base"], "native_spawns": kinds["native_spawn"], "authored_posts": kinds["post_authored"],
            "side_ops": kinds["side_op"], "anchors": kinds["anchor"],
            "verdicts": len(session.verdicts),
            "usable_post": len(self.usable(session_id, "post")), "usable_hold": len(self.usable(session_id, "hold")),
            "usable_vehicle": len(self.usable(session_id, "vehicle")),
            "usable_waypoint": len(self.usable(session_id, "waypoint")),
            "queued": len(session.queue), "in_flight": len(session.batch.pending) if session.batch else 0,
            "probe_seq": session.last_sent_seq, "confirmed_seq": session.floor_seq,
            "new_probes": session.new_probes, "new_probes_left": max(NEW_PROBE_CAP - session.new_probes, 0),
            "refused": session.refused, "unanswered": session.unanswered(), "ignored": session.ignored,
            "stalled": session.stalled, "keep_clear": len(session.anchors),
            "store": self._store if mirror is None or mirror.persist else "memory",
        }

    # ── Mirror file ──

    def _mirror(self, terrain: str, scenario: str) -> _Mirror:
        key = (terrain, scenario)
        mirror = self._mirrors.get(key)
        if mirror is not None:
            return mirror
        mirror = _Mirror(persist=terrain in wire.TERRAINS and scenario in wire.SCENARIOS)
        self._mirrors[key] = mirror
        if not mirror.persist:
            return mirror
        path = self.path_for(terrain, scenario)
        try:
            saved = _SavedMirror.model_validate(self._read(path))
        except FileNotFoundError:
            return mirror
        except (ValueError, OSError, RecursionError, TypeError):
            log.warning("[Census] mirror %s is unreadable; starting empty", path.name)
            return mirror
        if (saved.terrain, saved.scenario) != key:
            return mirror
        rows = [row.verdict() for row in saved.rows]
        pairs = [(row.site_id, row.kind) for row in rows]
        if (len(rows) == saved.enumerated and all(a.site_id < b.site_id for a, b in zip(rows, rows[1:]))
                and all(row.kind != PROBE_KIND and row.src != "probe" and not row.use for row in rows)
                and saved.digest == wire.census_digest(pairs)):
            mirror.digest, mirror.digest_order, mirror.rows = saved.digest, "sorted", rows
        mirror.saved = {item.session_id: item for item in saved.sessions}
        return mirror

    def _restore(self, session: _Session, saved: _SavedSession, mirror: _Mirror) -> None:
        session.enum_total = saved.enum_total
        session.reported_digest = saved.reported_digest
        session.mismatches = saved.mismatches
        session.gave_up = saved.gave_up
        session.cursor = saved.cursor
        asked = ((probe.site_id, probe.use, _probe(probe)) for probe in saved.asked)
        session.asked = {(site, use): probe for site, use, probe in asked if probe is not None}
        for row in saved.verdicts:
            key = (row.site_id, row.use)
            if key in session.asked and row.kind == PROBE_KIND and row.src == "probe":
                session.verdicts.setdefault(key, replace(row.verdict(), r=session.asked[key].r))
        session.queue = list(dict.fromkeys(key for key in saved.queue
                                          if key in session.asked and key not in session.verdicts))
        if saved.batch is not None:
            keys = list(dict.fromkeys(key for key in saved.batch.keys if key in session.asked))
            unanswered = {key for key in keys if key not in session.verdicts}
            if unanswered:
                session.queue = [key for key in session.queue if key not in unanswered]
                session.batch = _Batch(seq=saved.batch.seq, keys=keys, pending=unanswered,
                                       started=saved.batch.started, idle=saved.batch.idle,
                                       stalls=saved.batch.stalls)
        session.floor_seq = min(saved.floor_seq, SEQ_MAX)
        session.last_sent_seq = saved.last_sent_seq
        session.new_probes = max(saved.new_probes, len(session.asked))
        session.refused = saved.refused
        session.ignored, session.stalled = saved.ignored, saved.stalled
        session.retries = {(site, use): count for site, use, count in saved.retries if (site, use) in session.asked}
        session.anchors = [(float(x), float(z)) for x, z in saved.anchors]
        if (saved.complete and mirror.digest and saved.reported_digest == mirror.digest
                and saved.enum_total == len(mirror.rows)):
            session.rows = list(mirror.rows)
            session.row_ids = {row.site_id for row in session.rows}
            session.complete, session.digest, session.digest_order = True, mirror.digest, mirror.digest_order

    def _save(self, terrain: str, scenario: str) -> None:
        mirror = self._mirror(terrain, scenario)
        if not mirror.persist:
            return
        live = sorted((item for item in self._sessions.values() if (item.terrain, item.scenario) == (terrain, scenario)),
                      key=lambda item: item.order, reverse=True)
        sessions = [self._session_dict(item) for item in live[:SAVED_SESSIONS]]
        for saved in mirror.saved.values():
            if len(sessions) >= SAVED_SESSIONS:
                break
            sessions.append(saved.model_dump(mode="json"))
        data = {
            "schema_version": SCHEMA_VERSION, "terrain": terrain, "scenario": scenario,
            "digest": mirror.digest, "digest_order": mirror.digest_order, "enumerated": len(mirror.rows),
            "rows": [_row_dict(row) for row in mirror.rows], "sessions": sessions,
        }
        try:
            written = self._write(self.path_for(terrain, scenario), data)
        except (OSError, ValueError, TypeError):
            written = False
        if written is False:
            if self._store != "error":
                log.warning("[Census] could not write the census mirror; continuing in memory")
            self._store = "error"
        else:
            self._store = "ok"

    @staticmethod
    def _session_dict(session: _Session) -> dict:
        batch = session.batch
        return {
            "session_id": session.session_id, "instance": session.instance,
            "enum_total": session.enum_total, "reported_digest": session.reported_digest,
            "complete": session.complete, "mismatches": session.mismatches, "gave_up": session.gave_up,
            "cursor": session.cursor,
            "verdicts": [_row_dict(row) for _, row in sorted(session.verdicts.items())],
            "asked": [{"site_id": probe.site_id, "x": probe.x, "z": probe.z, "use": probe.use, "r": probe.r}
                      for probe in session.asked.values()],
            "queue": [list(key) for key in session.queue],
            "batch": None if batch is None else {
                "seq": batch.seq, "keys": [list(key) for key in batch.keys],
                "pending": [list(key) for key in batch.keys if key in batch.pending],
                "started": batch.started, "idle": batch.idle, "stalls": batch.stalls},
            "floor_seq": session.floor_seq, "last_sent_seq": session.last_sent_seq,
            "new_probes": session.new_probes, "refused": session.refused, "unanswered": session.unanswered(),
            "ignored": session.ignored, "stalled": session.stalled,
            "retries": [[site, use, count] for (site, use), count in sorted(session.retries.items())],
            "anchors": [[x, z] for x, z in session.anchors],
        }


_INSTANCE = re.compile(r"[a-zA-Z0-9_-]{16,64}")     # the bridge pickup_id
_SESSION = re.compile(r"[A-Za-z0-9_-]{8,64}")
_IDENTITY = re.compile(r"[a-z0-9_]{1,40}")         # terrain and scenario codes (safe in a file name)


def _matches(pattern: re.Pattern, value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _probe(saved: _SavedProbe) -> Probe | None:
    try:
        return Probe(saved.site_id, saved.x, saved.z, saved.use, saved.r)
    except ValueError:
        return None
